# Esteira de acessos da Nimbus

API (FastAPI) + workflow do Google ADK 2.2.0 que transforma um pedido do RH em texto livre nos acessos previstos pela política, criados uma única vez, com aprovação do gestor para o que é sensível.

## Arquitetura

Pacote `esteira/`:

| Arquivo | Papel |
|---|---|
| `esteira/api.py` | Rotas REST; roda o `Runner` do ADK (sessões em SQLite, `var/sessoes.db`) e devolve a projeção do pedido. |
| `esteira/workflow.py` | Grafo do ADK 2 e todos os nós. |
| `esteira/politica.py` | Cálculo dos acessos a partir de `dados/politica.json`, separação de sensíveis, e-mail da pessoa. |
| `esteira/diretorio.py` | Cliente MCP (streamable HTTP) do diretório. |
| `esteira/sistemas.py` | Cliente httpx assíncrono dos 4 sistemas, com idempotência e reconciliação. |
| `esteira/banco.py` | SQLite `var/esteira.db`: projeção do pedido (API) e trilha de auditoria. |

Grafo (`esteira/workflow.py`, no fim do arquivo):

```
START -> preparar_extracao -> extrator (Gemini, Output Schema) -> validar
validar --incompleto--> perguntar_rh (RequestInput) -> preparar_extracao   (ciclo)
validar --admissao--> planejar_admissao -> [prov_email | prov_github | prov_chat | prov_nuvem]
        -> join_prov -> avaliar_sensiveis
        avaliar_sensiveis --pedir--> pedir_aprovacao (RequestInput) -> decidir_aprovacao
        decidir_aprovacao --aprovado--> [sens_email|sens_github|sens_chat|sens_nuvem] -> join_sens -> concluir
        decidir_aprovacao --recusado--> concluir
        avaliar_sensiveis --concluir--> concluir
validar --desligamento--> planejar_desligamento -> [rev_*] -> join_rev -> concluir
```

- **`extrator`**: único componente probabilístico. `LlmAgent` sem ferramentas, com `output_schema=PedidoExtraido` (campos opcionais, nada é inventado). Modelo por `ESTEIRA_MODELO`.
- **`preparar_extracao`**: monta o texto do agente com o pedido original, os dados já validados e as listas de times/cargos/níveis obtidas por MCP; nas rodadas seguintes inclui a pergunta e a resposta do RH.
- **`validar`**: mescla a extração aos dados já validados (o que já foi validado nunca é sobrescrito), confere time, cargo, nível e colaborador (no desligamento) pelo MCP e roteia. Dado ausente ou inexistente gera pergunta ao RH.
- **`perguntar_rh` / `pedir_aprovacao`**: gravam a pendência no banco *antes* de dar `yield RequestInput`, que pausa o workflow.
- **`prov_*` / `sens_*` / `rev_*`**: um nó por sistema, executados em paralelo pelo grafo; `JoinNode` só libera o próximo nó quando todos terminam.
- **`concluir`**: único nó terminal (o ADK exige um só nó terminal com saída); define `concluido` ou `falhou`.
- **Persistência**: o estado do workflow (retomada) está nas sessões do ADK (`SqliteSessionService`); a API e a trilha usam `var/esteira.db`. O `pedido_id` é o id da sessão e o id da pendência é o `interrupt_id` do `RequestInput`. A resposta é devolvida com `create_request_input_response` (`FunctionResponse`) pelo `Runner`, funcionando mesmo após reiniciar o processo.
- **Trilha**: gravada diretamente pelos nós e pelo cliente dos sistemas (não por plugin), porque a saída do agente não chega ao plugin como saída de nó; `validar` recebe a saída estruturada e a registra (`pedido_extraido`). Eventos ordenados por `seq` autoincremental, o que dá ordem consistente entre ramos paralelos.

## Garantias

1. **Quem decide acesso é a política**: `esteira/politica.py` (`calcular_acessos`, `separar_sensiveis`) faz a união de `todos`, `por_time` e `por_nivel` lendo `dados/politica.json`; chamada em `planejar_admissao`. O modelo só preenche `PedidoExtraido`; time, cargo e nível são validados no diretório antes e nenhum nó de escrita lê a saída do modelo diretamente.
2. **Nada sensível sem o gestor**: `avaliar_sensiveis` → `pedir_aprovacao` (`RequestInput`, pendência `aprovacao` com gestor obtido por MCP e lista de sensíveis) → `decidir_aprovacao`. Só a rota `aprovado` leva aos nós `sens_*`; recusa vai a `concluir` sem erro. Os acessos comuns são criados antes da pausa. A API rejeita (409) resposta a pendência inexistente ou já consumida (`api.py: responder`).
3. **Cada acesso acontece uma vez só** (`esteira/sistemas.py`): e-mail trata 409 como já existente e, após falha ambígua, consulta a lista antes de repetir; GitHub usa o PUT idempotente; chat envia `Idempotency-Key` estável (`pedido:chat:canal:email`) em todas as tentativas; nuvem faz GET do estado real antes de **cada** POST. Até 8 tentativas, só para erros transitórios (timeout, 5xx, 429); outros erros são definitivos. Nenhuma decisão de retentativa usa o modelo.
4. **Os quatro sistemas em paralelo**: fan-out `planejar_admissao -> (prov_*)` e `JoinNode` em `workflow.py`. No `GET /admin/registro` as escritas de sistemas diferentes têm intervalos sobrepostos.
5. **Desligamento não deixa sobra**: nós `rev_*` consultam o estado real, removem e repetem até a consulta confirmar a ausência (`Nimbus._revogar`). GitHub e chat percorrem todos os times/canais citados na política (`politica.recursos_da_politica`); na nuvem removem todas as atribuições listadas para o e-mail da pessoa. Nada é feito por e-mail de outra pessoa.

Limitações do ADK e contornos: (a) o workflow aceita um único nó terminal com saída, então todos os caminhos convergem em `concluir`; (b) a saída do agente não chega ao plugin, por isso a trilha é gravada nos nós; (c) ciclos só são aceitos com arestas condicionais, por isso `validar` roteia para `perguntar_rh`. O ambiente de desenvolvimento tinha proxy HTTP: `esteira/config.py` acrescenta `localhost` ao `NO_PROXY`.

## Como rodar

Pré-requisitos: [uv](https://docs.astral.sh/uv/) (instala o Python 3.12 pedido em `.python-version`) e uma chave do Google AI Studio.

```
cp .env.example .env     # preencha GOOGLE_API_KEY
uv sync
uv run nimbus-sistemas   # terminal 1: http://localhost:8100
uv run nimbus-diretorio  # terminal 2: http://localhost:8765/mcp
uv run esteira-api       # terminal 3: http://localhost:8000
```

Variáveis do `.env`: `GOOGLE_API_KEY`, `ESTEIRA_MODELO` (padrão e modelo validado: `gemini-3.5-flash-lite`), `NIMBUS_SISTEMAS_URL`, `NIMBUS_DIRETORIO_URL`. Dados locais ficam em `var/` (ignorado pelo Git). Para reproduzir o fluxo do avaliador, chame `POST http://localhost:8100/admin/reset` **uma única vez, no início**, e siga os cenários em sequência sem novo reset (os passos dependem do estado anterior, p. ex. o desligamento de Marcos). Verificações: `uv run nimbus-verificar --pessoa carla.mendes@nimbus.dev --time risco --cargo engenheiro-de-software --nivel pleno` (e demais comandos do enunciado).

### Ambientes com proxy

Sem proxy nas variáveis de ambiente, nada a fazer. Com proxy (testado com `http_proxy`/`https_proxy`), o tráfego para `localhost` precisa ser excluído, mas o acesso externo ao Gemini deve continuar passando pelo proxy:

- **API (`esteira-api`)**: `esteira/config.py` já acrescenta `localhost` e `127.0.0.1` a `NO_PROXY`/`no_proxy`, mantendo os proxies para o Gemini.
- **Verificador (`nimbus-verificar`) e `curl`**: são processos separados (e `nimbus/` não pode ser alterado), então exporte antes, nas duas grafias: `export NO_PROXY=localhost,127.0.0.1 no_proxy=localhost,127.0.0.1`. Para `curl`, use também `--noproxy '*'`. Com isso o verificador não tenta sair pelo proxy (sem isso, o proxy responde 503 e o verificador sai com código 2).
- **Proxy SOCKS herdado (`ALL_PROXY`/`all_proxy=socks5://...`)**: o `httpx` exige o pacote `socksio`, que não é dependência do projeto; o verificador e a API falham com `ImportError: Using SOCKS proxy...` mesmo com `NO_PROXY`. Solução: remova só essas variáveis no processo (`env -u ALL_PROXY -u all_proxy uv run nimbus-verificar ...` e o mesmo para `uv run esteira-api`). Se o acesso ao Gemini exigir esse proxy SOCKS, mantenha `HTTPS_PROXY`/`https_proxy` apontando para um proxy HTTP compatível, ou instale `httpx[socks]` por conta própria.
- `http_proxy`/`HTTP_PROXY` e `https_proxy`/`HTTPS_PROXY` não precisam ser removidos; basta o `NO_PROXY` acima.
