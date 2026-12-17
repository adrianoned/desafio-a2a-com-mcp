#!/usr/bin/env python3
"""Agente A2A da Hill Valley Tech.

Por dentro é um host MCP: descobre as tools do servidor, lê o recurso da
política e chama as tools. Por fora é um servidor A2A v1.0 (JSON-RPC sobre
HTTP) na porta 7300, com Agent Card, SendMessage e GetTask.

A ponte: quando o servidor MCP responde `input_required`, o agente pausa a
Task em TASK_STATE_INPUT_REQUIRED e guarda o requestState ligado àquela Task;
quando a resposta chega, repete o tools/call com um id JSON-RPC novo.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from mcp import Client, Implementation
from mcp_types import ElicitResult, InputRequiredResult

MCP_URL = "http://127.0.0.1:7301/mcp"
HOST = "127.0.0.1"
PORT = 7300

# --------------------------------------------------------------------------- #
# Estado do agente
# --------------------------------------------------------------------------- #
LOOP = asyncio.new_event_loop()
CLIENT: Client | None = None
POLITICA_VERSAO: str | None = None

TASKS: dict[str, dict] = {}

CARD = {
    "name": "Central de Salas",
    "description": "Reserva salas de reuniao da Hill Valley Tech.",
    "provider": {
        "organization": "Hill Valley Tech",
        "url": "https://hillvalley.example",
    },
    "version": "1.0.0",
    "supportedInterfaces": [
        {
            "url": "http://127.0.0.1:7300/a2a",
            "protocolBinding": "JSONRPC",
            "protocolVersion": "1.0",
        }
    ],
    "capabilities": {
        "streaming": False,
        "pushNotifications": False,
        "extendedAgentCard": False,
    },
    "defaultInputModes": ["text/plain"],
    "defaultOutputModes": ["text/plain"],
    "skills": [
        {
            "id": "reservar-sala",
            "name": "Reservar sala",
            "description": "Reserva uma sala em um intervalo. Se houver conflito, pergunta qual alternativa usar.",
            "tags": ["salas", "agenda"],
            "inputModes": ["text/plain"],
            "outputModes": ["text/plain"],
            "examples": [
                "reservar sala=sala-garagem inicio=2026-11-03T14:00:00-03:00 fim=2026-11-03T15:00:00-03:00 responsavel=Marty"
            ],
        }
    ],
}

ESTADOS_TERMINAIS = {"TASK_STATE_COMPLETED", "TASK_STATE_CANCELED", "TASK_STATE_FAILED"}


class JsonRpcError(Exception):
    def __init__(self, code: int, message: str):
        self.code = code
        self.message = message


# --------------------------------------------------------------------------- #
# Inicialização do cliente MCP (descoberta + leitura do recurso)
# --------------------------------------------------------------------------- #
async def _elicitation_dummy(context, params):
    # Nunca é chamada no caminho de execução: usamos allow_input_required=True.
    # Sua presença apenas faz o cliente declarar a capability de elicitação.
    return ElicitResult(action="decline")


async def _init_client() -> None:
    global CLIENT, POLITICA_VERSAO
    client = Client(
        server=MCP_URL,
        mode="2026-07-28",
        client_info=Implementation(name="agente-central-de-salas", version="1.0.0"),
        elicitation_callback=_elicitation_dummy,
    )
    await client.__aenter__()
    # Descoberta em runtime: tools/list antes da primeira chamada.
    await client.list_tools()
    # Lê o recurso da política e extrai a versão da primeira linha.
    resource = await client.read_resource("politica://uso")
    texto = resource.contents[0].text
    POLITICA_VERSAO = texto.splitlines()[0].split(":", 1)[1].strip()
    CLIENT = client


def _run(coro, timeout: float = 60.0):
    return asyncio.run_coroutine_threadsafe(coro, LOOP).result(timeout)


# --------------------------------------------------------------------------- #
# Parsing do formato fixo
# --------------------------------------------------------------------------- #
def _parse_pedido(texto: str) -> dict | None:
    partes = texto.split()
    if not partes or partes[0] != "reservar":
        return None
    args: dict = {}
    for token in partes[1:]:
        if "=" in token:
            chave, valor = token.split("=", 1)
            args[chave] = valor
    if not {"sala", "inicio", "fim", "responsavel"} <= set(args):
        return None
    return args


def _parse_escolha(texto: str) -> str | None:
    t = texto.strip()
    if t.startswith("escolha="):
        return t[len("escolha="):]
    return None


# --------------------------------------------------------------------------- #
# Representação A2A da Task
# --------------------------------------------------------------------------- #
def _msg_agente(task: dict, texto: str) -> dict:
    return {
        "messageId": f"msg-{secrets.token_hex(6)}",
        "role": "ROLE_AGENT",
        "parts": [{"text": texto}],
        "taskId": task["id"],
        "contextId": task["contextId"],
    }


def _msg_usuario(task: dict, texto: str) -> dict:
    return {
        "messageId": f"msg-{secrets.token_hex(6)}",
        "role": "ROLE_USER",
        "parts": [{"text": texto}],
    }


def _task_response(task: dict) -> dict:
    return {
        "id": task["id"],
        "contextId": task["contextId"],
        "status": {"state": task["state"], "message": task["last_message"]},
        "history": list(task["history"]),
        "artifacts": list(task["artifacts"]),
    }


def _pausar(task: dict, enum: list[str]) -> dict:
    texto = "alternativas: " + ", ".join(enum)
    msg = _msg_agente(task, texto)
    task["history"].append(msg)
    task["last_message"] = msg
    task["state"] = "TASK_STATE_INPUT_REQUIRED"
    return _task_response(task)


def _concluir(task: dict, dados: dict) -> dict:
    artifact = {
        "artifactId": f"art-{secrets.token_hex(6)}",
        "name": "reserva",
        "parts": [
            {
                "text": json.dumps(
                    {
                        "reserva": dados.get("reserva"),
                        "sala": dados.get("sala"),
                        "inicio": dados.get("inicio"),
                        "fim": dados.get("fim"),
                        "responsavel": dados.get("responsavel"),
                        "politica": POLITICA_VERSAO,
                    }
                )
            }
        ],
    }
    msg = _msg_agente(task, f"Reserva {dados.get('reserva')} confirmada na {dados.get('sala')}.")
    task["history"].append(msg)
    task["last_message"] = msg
    task["artifacts"].append(artifact)
    task["state"] = "TASK_STATE_COMPLETED"
    return _task_response(task)


def _falhar(task: dict, texto: str) -> dict:
    msg = _msg_agente(task, texto)
    task["history"].append(msg)
    task["last_message"] = msg
    task["state"] = "TASK_STATE_FAILED"
    return _task_response(task)


def _cancelar(task: dict) -> dict:
    msg = _msg_agente(task, "Reserva recusada.")
    task["history"].append(msg)
    task["last_message"] = msg
    task["state"] = "TASK_STATE_CANCELED"
    return _task_response(task)


def _meta(traceparent: str | None) -> dict:
    meta: dict = {}
    if traceparent:
        meta["traceparent"] = traceparent
    return meta


def _dados_de(resultado) -> dict:
    structured = getattr(resultado, "structured_content", None)
    return structured if isinstance(structured, dict) else {}


# --------------------------------------------------------------------------- #
# Chamadas ao servidor MCP
# --------------------------------------------------------------------------- #
async def _chamar_reservar(args: dict, traceparent, *, input_responses=None, request_state=None):
    assert CLIENT is not None
    return await CLIENT.session.call_tool(
        "reservar_sala",
        {
            "sala": args["sala"],
            "inicio": args["inicio"],
            "fim": args["fim"],
            "responsavel": args["responsavel"],
        },
        meta=_meta(traceparent),
        input_responses=input_responses,
        request_state=request_state,
        allow_input_required=True,
    )


# --------------------------------------------------------------------------- #
# Máquina de estados da Task
# --------------------------------------------------------------------------- #
async def _nova_task(texto: str, traceparent) -> dict:
    task = {
        "id": f"task-{secrets.token_hex(6)}",
        "contextId": f"ctx-{secrets.token_hex(6)}",
        "state": "TASK_STATE_WORKING",
        "history": [],
        "artifacts": [],
        "last_message": None,
        "pending": None,
    }
    TASKS[task["id"]] = task
    task["history"].append(_msg_usuario(task, texto))

    args = _parse_pedido(texto)
    if args is None:
        return _falhar(task, "pedido invalido")

    resultado = await _chamar_reservar(args, traceparent)

    if isinstance(resultado, InputRequiredResult):
        key = next(iter(resultado.input_requests))
        request = resultado.input_requests[key]
        schema = getattr(request.params, "requested_schema", None) or {}
        sala_prop = (schema.get("properties") or {}).get("sala", {})
        enum = sala_prop.get("enum") or ([sala_prop["const"]] if "const" in sala_prop else [])
        task["pending"] = {
            "key": key,
            "enum": enum,
            "request_state": resultado.request_state,
            "args": args,
        }
        return _pausar(task, enum)

    if getattr(resultado, "is_error", False):
        erro = " ".join(getattr(c, "text", "") for c in resultado.content)
        return _falhar(task, erro)

    return _concluir(task, _dados_de(resultado))


async def _continuar_task(task: dict, texto: str, traceparent) -> dict:
    pending = task["pending"]
    enum = pending["enum"]
    escolha = _parse_escolha(texto)

    if escolha is None or (escolha != "recusar" and escolha not in enum):
        return _pausar(task, enum)

    args = pending["args"]
    if escolha == "recusar":
        await _chamar_reservar(
            args,
            traceparent,
            input_responses={pending["key"]: {"action": "decline"}},
            request_state=pending["request_state"],
        )
        return _cancelar(task)

    resultado = await _chamar_reservar(
        args,
        traceparent,
        input_responses={pending["key"]: {"action": "accept", "content": {"sala": escolha}}},
        request_state=pending["request_state"],
    )
    if getattr(resultado, "is_error", False):
        erro = " ".join(getattr(c, "text", "") for c in resultado.content)
        return _falhar(task, erro)
    return _concluir(task, _dados_de(resultado))


async def _handle_send_message(message: dict, traceparent) -> dict:
    texto = "".join(p.get("text", "") for p in message.get("parts", []))
    task_id = message.get("taskId")

    if task_id is None:
        return await _nova_task(texto, traceparent)

    task = TASKS.get(task_id)
    if task is None:
        raise JsonRpcError(-32602, "Task nao encontrada")
    if task["state"] in ESTADOS_TERMINAIS:
        raise JsonRpcError(-32602, "Task em estado terminal")

    task["history"].append(_msg_usuario(task, texto))
    if task["state"] != "TASK_STATE_INPUT_REQUIRED":
        return _task_response(task)
    return await _continuar_task(task, texto, traceparent)


async def _handle_jsonrpc(request: dict, traceparent) -> dict:
    rid = request.get("id")
    method = request.get("method")
    params = request.get("params") or {}

    try:
        if method == "SendMessage":
            task = await _handle_send_message(params.get("message") or {}, traceparent)
            return {"jsonrpc": "2.0", "id": rid, "result": {"task": task}}
        if method == "GetTask":
            task = TASKS.get(params.get("id"))
            if task is None:
                raise JsonRpcError(-32602, "Task nao encontrada")
            return {"jsonrpc": "2.0", "id": rid, "result": {"task": _task_response(task)}}
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "Method not found"}}
    except JsonRpcError as exc:
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": exc.code, "message": exc.message}}


# --------------------------------------------------------------------------- #
# Servidor HTTP A2A
# --------------------------------------------------------------------------- #
class _Handler(BaseHTTPRequestHandler):
    def _respond(self, status: int, obj) -> None:
        body = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path == "/.well-known/agent-card.json":
            self._respond(200, CARD)
        else:
            self._respond(404, {"error": "not found"})

    def do_POST(self) -> None:
        if self.path != "/a2a":
            self._respond(404, {"error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            request = json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            self._respond(
                400,
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}},
            )
            return
        traceparent = self.headers.get("traceparent")
        response = _run(_handle_jsonrpc(request, traceparent))
        self._respond(200, response)

    def log_message(self, format, *args) -> None:
        pass


def main() -> None:
    # Inicializa o cliente MCP dentro do loop dedicado.
    def _iniciar_loop() -> None:
        asyncio.set_event_loop(LOOP)
        LOOP.run_forever()

    threading.Thread(target=_iniciar_loop, daemon=True).start()

    # O servidor MCP pode demorar a subir; tenta a descoberta algumas vezes.
    for tentativa in range(30):
        try:
            _run(_init_client())
            break
        except Exception as exc:  # inclui CancelledError do run_coroutine_threadsafe
            print(f"[agente] tentativa {tentativa + 1} de conectar ao MCP falhou: {exc}", flush=True)
            time.sleep(1)
    else:
        raise SystemExit("nao consegui conectar ao servidor MCP")

    httpd = ThreadingHTTPServer((HOST, PORT), _Handler)
    print(f"[agente] A2A em http://{HOST}:{PORT}", flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
