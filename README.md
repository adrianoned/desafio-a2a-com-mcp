# A Ponte: um agente A2A com MCP por dentro

*Onde termina a profundidade e começa o alcance*

Dois processos separados que, juntos, implementam o ciclo completo de reserva de
salas da Hill Valley Tech:

- **`servidor-mcp/`** — um servidor MCP em Streamable HTTP (porta `7301`, endpoint
  `/mcp`) que expõe três tools (`listar_salas`, `consultar_disponibilidade`,
  `reservar_sala`) e um resource (`politica://uso`). A tool de reserva implementa o
  ciclo de MRTR: em conflito devolve `input_required` com uma elicitação em form
  mode e um `requestState` selado.
- **`agente/`** — um processo que é, por dentro, um host MCP (descobre as tools,
  lê o resource e chama as tools) e, por fora, um servidor A2A v1.0 (porta `7300`,
  JSON-RPC sobre HTTP em `/a2a` e Agent Card em `/.well-known/agent-card.json`).

Nenhum dos dois usa LLM. O agente interpreta um pedido em formato fixo e decide por
regra — quem chama o agente não tem como saber se por trás dele existe um modelo,
um grafo ou um `if`.

---

## Como rodar

Pré-requisitos: Python 3.10 ou superior e `pip`.

A partir de um clone limpo:

```bash
# 1. Ambiente virtual e dependências (travadas no pyproject.toml)
python3 -m venv .venv
source .venv/bin/activate
pip install -e .

# 2. Chave de integridade do requestState (>= 32 bytes de aleatoriedade).
#    Gere a sua e exporte no terminal do servidor — nunca commite o valor.
export REQUEST_STATE_SECRET="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"

# 3. Terminal 1: servidor MCP (porta 7301)
python3 servidor-mcp/server.py

# 4. Terminal 2: agente A2A (porta 7300)
python3 agente/agent.py

# 5. Terminal 3: validador
python3 validador/validar.py --agente http://localhost:7300 --mcp http://localhost:7301
```

O validador assume o agente em `http://localhost:7300` e o servidor MCP em
`http://localhost:7301`. Rode sempre com os dois processos recém-iniciados: as
reservas criadas por uma execução mudam o resultado da seguinte.

---

## Onde a ponte acontece

A ponte é a costura entre os dois mecanismos de estado sem sessão: o
`requestState` do MCP (devolvido ao cliente e reenviado no retry) e a Task do A2A
(com identidade, estado e produto). Ela vive em `agente/agent.py`, em dois pontos.

1. **Do `input_required` do MCP para o `TASK_STATE_INPUT_REQUIRED`** — na função
   `_nova_task`, quando `CLIENT.session.call_tool(..., allow_input_required=True)`
   devolve um `InputRequiredResult`, o agente lê o `enum` do `requestedSchema` da
   elicitação, monta a linha `alternativas: <ids>` e chama `_pausar`, que põe a
   Task em `TASK_STATE_INPUT_REQUIRED` e guarda, no campo `pending` da Task, a chave
   de `inputRequests`, o `requestState` (opaco, sem abrir) e os argumentos originais.

2. **Do `requestState` de volta para o servidor** — na função `_continuar_task`,
   quando chega um `SendMessage` com `taskId` e o texto `escolha=<valor>`, o agente
   repete `tools/call` com um id JSON-RPC novo, levando `inputResponses` com a mesma
   chave que veio no `inputRequests` e o `requestState` ecoado sem modificação
   (via `request_state=pending["request_state"]`). O SDK do cliente gera um id novo
   a cada `send_request`, então o retry nunca reaproveita o id do request inicial.

O `requestState` nunca é exposto no card, no artifact nem em nenhuma mensagem
devolvida ao cliente A2A — ele só existe dentro de `pending` e volta para o servidor.

---

## Decisões técnicas

**Proteção do `requestState`.** O servidor usa o middleware `RequestStateBoundary`
do SDK Python (`mcp==2.3.0`) com `RequestStateSecurity(keys=[REQUEST_STATE_SECRET])`.
O valor é selado com AES-256-GCM (chave derivada por HKDF-SHA256), então ele é
ilegível e, sobretudo, adulterável: qualquer troca de caractere é detectada na
verificação e rejeitada com `-32602`. O token carrega `iat`/`exp`, bind de método,
bind de target/argumentos (digest) e um audience (o nome do servidor). O conteúdo
interno do estado (o pedido original) viaja dentro do token — o servidor não guarda
nada em memória entre o `input_required` e o retry, e um retry apresentado depois
de reiniciar o processo funciona.

**Validade.** O TTL é de 600 segundos (10 minutos), dentro da faixa de 5 a 30
minutos exigida. A chave vem exclusivamente da variável de ambiente
`REQUEST_STATE_SECRET` (nunca do código) e precisa ter ao menos 32 bytes.

**Estado das Tasks.** As Tasks do agente ficam em um dicionário em memória
(`TASKS` em `agente/agent.py`), com `id`, `contextId`, estado, histórico, artifacts
e o `pending` (chave da elicitação, `enum`, `requestState` e argumentos). O estado
pausado é por Task: duas Tasks em conflito, pausadas ao mesmo tempo, terminam cada
uma com a sua reserva, sem trocar de `requestState`.

**Binds que rejeitam argumentos adulterados.** O `RequestStateBoundary` computa um
digest dos `arguments` no momento em que sela o estado e o confere no retry. Assim,
um retry com argumentos divergentes do que foi selado é rejeitado com `-32602`
antes mesmo de chegar à tool — a divergência nunca toma efeito.

**Capability de elicitação.** O agente declara `elicitation` em form mode
(`{"elicitation": {"form": {}}}`) em todos os requests MCP; o servidor só envia a
elicitação a clientes que a declararam, respondendo `-32021` com
`data.requiredCapabilities` caso contrário. Como o agente usa
`allow_input_required=True`, o cliente MCP não responde a elicitação sozinho — o
`input_required` cru chega até a máquina de estados da Task.

**Trace.** Quando o cliente A2A envia o header `traceparent`, o agente propaga o
mesmo trace-id no `_meta.traceparent` de todos os requests MCP daquela Task. O
servidor registra, no stderr, o método, o id e o `traceparent` de cada request
(middleware `_log_request` em `servidor-mcp/server.py`).

---

## Saída do validador

Última execução, com os dois processos recém-iniciados:

```
trace-id desta execucao: 1054496503f8cb718f428a8b1845a275
procure esse valor no stderr do servidor MCP para conferir a propagacao do traceparent.

PASS 01 tools/list traz as tres tools
PASS 02 toda tool tem inputSchema de objeto
PASS 03 listar_salas devolve structuredContent e o mesmo JSON em texto
PASS 04 _meta sem protocolVersion devolve -32602 e HTTP 400
PASS 05 _meta sem clientCapabilities devolve -32602 e HTTP 400
PASS 06 tool inexistente e recusada, por -32602 ou por isError
PASS 07 resources/read de politica://uso devolve a politica
PASS 08 resources/read de URI inexistente devolve -32602
PASS 09 sala inexistente devolve isError com a mensagem exata
PASS 10 fora da janela devolve isError com a mensagem exata
PASS 11 duracao acima de 2h devolve isError com a mensagem exata
PASS 12 intervalo invertido devolve isError com a mensagem exata
PASS 13 conflito devolve input_required com inputRequests e requestState
PASS 14 a elicitation e form mode e oferece as alternativas na ordem certa
PASS 15 conflito sem a capability elicitation devolve -32021 e HTTP 400
PASS 16 retry com inputResponses e requestState conclui a reserva
PASS 17 requestState adulterado e rejeitado com -32602
PASS 18 argumentos adulterados no retry nao tomam efeito
PASS 19 recusa conclui sem reservar e sem isError
PASS 20 conflito sem alternativa possivel devolve isError com a mensagem exata

PASS 21 agent card responde 200 no well-known com JSON
PASS 22 o card declara a interface JSON-RPC com url e versao 1.0
PASS 23 o card declara a skill reservar-sala
PASS 24 SendMessage com sala livre conclui a Task
PASS 25 o artifact chama reserva e traz a versao da politica
PASS 26 GetTask devolve id, contextId e estado corrente
PASS 27 SendMessage com sala ocupada pausa a Task
PASS 28 a Task pausada lista as alternativas na ordem certa
PASS 29 escolha fora do enum mantem a Task pausada
PASS 30 a continuacao conclui a Task na sala escolhida
PASS 31 SendMessage em Task terminal e recusado
PASS 32 a recusa termina a Task em CANCELED
PASS 33 duas Tasks pausadas ao mesmo tempo concluem cada uma com a sua reserva
PASS 34 nenhuma resposta A2A carrega o requestState
PASS 35 sala inexistente termina a Task em FAILED com a mensagem da tool
PASS 36 o agente e deterministico: o mesmo pedido produz a mesma pausa

resumo: 36 passaram, 0 falharam, de 36 verificacoes
```
