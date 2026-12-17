#!/usr/bin/env python3
"""Servidor MCP da Hill Valley Tech.

Expõe as salas de reunião como ferramentas e a política de uso como recurso.

- Transporte: Streamable HTTP, endpoint único em /mcp, porta 7301.
- MRTR: a tool `reservar_sala` devolve `input_required` quando o intervalo
  conflita, com uma elicitação em form mode e um `requestState` selado com
  AES-256-GCM (chave em REQUEST_STATE_SECRET).
- Sem estado entre requests: o pedido original viaja dentro do requestState,
  e o middleware RequestStateBoundary do SDK rejeita adulteração e expiração.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from pydantic import BaseModel

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.request_state import RequestStateSecurity
from mcp.shared.exceptions import MCPError
from mcp_types import (
    MISSING_REQUIRED_CLIENT_CAPABILITY,
    ElicitRequest,
    ElicitRequestFormParams,
    InputRequiredResult,
)

# --------------------------------------------------------------------------- #
# Dados do domínio (somente leitura; reservas ficam em memória)
# --------------------------------------------------------------------------- #
DADOS = Path(__file__).resolve().parent.parent / "dados"

SAO_PAULO = timezone(timedelta(hours=-3))
JANELA_INICIO_MINUTOS = 8 * 60   # 08:00
JANELA_FIM_MINUTOS = 20 * 60     # 20:00
DURACAO_MAXIMA = timedelta(hours=2)

INPUT_REQUESTS_KEY = "escolha_de_sala"


def _load_json(nome: str) -> list:
    return json.loads((DADOS / nome).read_text())


SALAS = _load_json("salas.json")
salas_by_id = {s["id"]: s for s in SALAS}

reservas: list[dict] = list(_load_json("reservas.json"))
_proximo_id = len(reservas) + 1

POLITICA_TEXTO = (DADOS / "politica-de-uso.md").read_text()
POLITICA_VERSAO = POLITICA_TEXTO.splitlines()[0].split(":", 1)[1].strip()


# --------------------------------------------------------------------------- #
# Regras de negócio (fonte única de verdade no enunciado)
# --------------------------------------------------------------------------- #
def _parse_dt(valor: str) -> datetime:
    return datetime.fromisoformat(valor)


def _local_minutos(dt: datetime) -> int:
    local = dt.astimezone(SAO_PAULO)
    return local.hour * 60 + local.minute


def _validar(sala: str, inicio: str, fim: str) -> tuple[datetime, datetime]:
    """Valida sala e política. Levanta ToolError com as mensagens exatas."""
    if sala not in salas_by_id:
        raise ToolError(f"Sala inexistente: {sala}")

    i = _parse_dt(inicio)
    f = _parse_dt(fim)

    if f <= i:
        raise ToolError("Intervalo invalido: fim deve ser posterior a inicio")

    if (f - i) > DURACAO_MAXIMA:
        raise ToolError("Duracao acima do limite: a politica permite no maximo 2 horas")

    if not (JANELA_INICIO_MINUTOS <= _local_minutos(i) and _local_minutos(f) <= JANELA_FIM_MINUTOS):
        raise ToolError("Fora da janela de uso: a politica permite reservas entre 08:00 e 20:00")

    return i, f


def _conflitos(sala: str, i: datetime, f: datetime) -> list[dict]:
    out: list[dict] = []
    for r in reservas:
        if r["sala"] != sala:
            continue
        ri = _parse_dt(r["inicio"])
        rf = _parse_dt(r["fim"])
        if ri < f and rf > i:
            out.append({"id": r["id"], "inicio": r["inicio"], "fim": r["fim"], "responsavel": r["responsavel"]})
    return out


def _alternativas(sala: str, i: datetime, f: datetime) -> list[str]:
    """Salas livres no intervalo, com capacidade >= à pedida, no máx. 3.

    Ordenadas por capacidade crescente e, em empate, por id alfabético.
    """
    capacidade = salas_by_id[sala]["capacidade"]
    livres = [s for s in SALAS if s["capacidade"] >= capacidade and not _conflitos(s["id"], i, f)]
    livres.sort(key=lambda s: (s["capacidade"], s["id"]))
    return [s["id"] for s in livres[:3]]


def _criar_reserva(sala: str, inicio: str, fim: str, responsavel: str) -> "ReservaOut":
    global _proximo_id
    rid = f"res-{_proximo_id:04d}"
    _proximo_id += 1
    reservas.append(
        {"id": rid, "sala": sala, "inicio": inicio, "fim": fim, "responsavel": responsavel}
    )
    return ReservaOut(
        reserva=rid,
        reservado=True,
        sala=sala,
        inicio=inicio,
        fim=fim,
        responsavel=responsavel,
        politica=POLITICA_VERSAO,
        motivo=None,
    )


# --------------------------------------------------------------------------- #
# Modelos de saída (geram os outputSchema das tools)
# --------------------------------------------------------------------------- #
class SalaOut(BaseModel):
    id: str
    nome: str
    capacidade: int
    recursos: list[str]


class ListaDeSalas(BaseModel):
    salas: list[SalaOut]


class ConflitoOut(BaseModel):
    id: str
    inicio: str
    fim: str
    responsavel: str


class Disponibilidade(BaseModel):
    sala: str
    livre: bool
    conflitos: list[ConflitoOut]


class ReservaOut(BaseModel):
    reserva: str | None = None
    reservado: bool = True
    sala: str | None = None
    inicio: str | None = None
    fim: str | None = None
    responsavel: str | None = None
    politica: str | None = None
    motivo: str | None = None


# --------------------------------------------------------------------------- #
# Servidor
# --------------------------------------------------------------------------- #
def _ler_secret() -> str:
    secret = os.environ.get("REQUEST_STATE_SECRET")
    if not secret:
        print(
            "erro: REQUEST_STATE_SECRET nao definido. "
            "Gere com: python3 -c \"import secrets; print(secrets.token_hex(32))\"",
            file=sys.stderr,
        )
        sys.exit(1)
    if len(secret.encode()) < 32:
        print("erro: REQUEST_STATE_SECRET precisa ter ao menos 32 bytes.", file=sys.stderr)
        sys.exit(1)
    return secret


server = MCPServer(
    name="central-de-salas",
    version="1.0.0",
    request_state_security=RequestStateSecurity(keys=[_ler_secret()]),
)


async def _log_request(ctx, call_next):
    """Registra método, id e traceparent (quando presente) no stderr."""
    params = ctx.params or {}
    meta = params.get("_meta") or {}
    traceparent = meta.get("traceparent")
    print(
        f"[mcp] method={ctx.method} id={ctx.request_id} traceparent={traceparent}",
        file=sys.stderr,
        flush=True,
    )
    return await call_next(ctx)


server.middleware.append(_log_request)


@server.tool()
async def listar_salas() -> ListaDeSalas:
    """Lista todas as salas com capacidade e recursos."""
    return ListaDeSalas(salas=[SalaOut(**s) for s in SALAS])


@server.tool()
async def consultar_disponibilidade(sala: str, inicio: str, fim: str) -> Disponibilidade:
    """Diz se uma sala esta livre no intervalo, e quais reservas conflitam."""
    i, f = _validar(sala, inicio, fim)
    conflitos = _conflitos(sala, i, f)
    return Disponibilidade(
        sala=sala,
        livre=not conflitos,
        conflitos=[ConflitoOut(**c) for c in conflitos],
    )


@server.tool()
async def reservar_sala(
    sala: str, inicio: str, fim: str, responsavel: str, ctx: Context
) -> ReservaOut | InputRequiredResult:
    """Reserva uma sala. Se o intervalo estiver ocupado, pergunta qual alternativa usar."""
    # Retry: reconstruir o pedido original a partir do requestState selado.
    if ctx.request_state is not None:
        original = json.loads(ctx.request_state)
        sala = original["sala"]
        inicio = original["inicio"]
        fim = original["fim"]
        responsavel = original["responsavel"]
        _validar(sala, inicio, fim)

        resposta = (ctx.input_responses or {}).get(INPUT_REQUESTS_KEY)
        if resposta is None:
            raise ToolError("Sem alternativas disponiveis no intervalo")

        if isinstance(resposta, dict):
            action = resposta.get("action")
            content = resposta.get("content") or {}
        else:
            action = getattr(resposta, "action", None)
            content = getattr(resposta, "content", None) or {}

        if action in ("decline", "cancel"):
            return ReservaOut(reservado=False, motivo="recusado")

        escolhida = content.get("sala") if isinstance(content, dict) else None
        if not escolhida:
            raise ToolError("Sem alternativas disponiveis no intervalo")
        return _criar_reserva(escolhida, inicio, fim, responsavel)

    # Primeira chamada.
    i, f = _validar(sala, inicio, fim)
    conflitos = _conflitos(sala, i, f)
    if not conflitos:
        return _criar_reserva(sala, inicio, fim, responsavel)

    alts = _alternativas(sala, i, f)
    if not alts:
        raise ToolError("Sem alternativas disponiveis no intervalo")

    # O servidor não manda elicitação para cliente sem a capability de form mode.
    caps = ctx.client_capabilities
    elicitation = caps.elicitation if caps is not None else None
    if elicitation is None or elicitation.form is None:
        raise MCPError(
            code=MISSING_REQUIRED_CLIENT_CAPABILITY,
            message=(
                "Client did not declare the form elicitation capability "
                f"required by resolver '{INPUT_REQUESTS_KEY}'"
            ),
            data={"requiredCapabilities": {"elicitation": {"form": {}}}},
        )

    requested_schema = {
        "type": "object",
        "properties": {"sala": {"type": "string", "enum": alts}},
        "required": ["sala"],
    }
    # O estado interno carrega o pedido original; a integridade/expiração ficam
    # por conta do RequestStateBoundary (AES-GCM).
    estado_interno = json.dumps(
        {"sala": sala, "inicio": inicio, "fim": fim, "responsavel": responsavel}
    )
    return InputRequiredResult(
        input_requests={
            INPUT_REQUESTS_KEY: ElicitRequest(
                params=ElicitRequestFormParams(
                    message="A sala pedida esta ocupada nesse intervalo. Escolha uma alternativa.",
                    requested_schema=requested_schema,
                )
            )
        },
        request_state=estado_interno,
    )


@server.resource(uri="politica://uso", name="politica", mime_type="text/markdown")
def politica() -> str:
    """Política de uso das salas."""
    return POLITICA_TEXTO


if __name__ == "__main__":
    server.run(
        transport="streamable-http",
        host="127.0.0.1",
        port=7301,
        streamable_http_path="/mcp",
        stateless_http=True,
    )
