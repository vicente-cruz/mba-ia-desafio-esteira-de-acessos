"""API REST da esteira: abre pedidos, recebe respostas e consulta pedido e trilha."""

import asyncio
import logging
import uuid
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException
from google.adk.apps import App
from google.adk.runners import Runner
from google.adk.sessions.sqlite_session_service import SqliteSessionService
from google.adk.workflow.utils._workflow_hitl_utils import create_request_input_response
from google.genai import types
from pydantic import BaseModel, ConfigDict

from esteira import banco
from esteira.config import APP_NAME, BANCO_SESSOES, USER_ID
from esteira.workflow import workflow

log = logging.getLogger("esteira")
sessoes = SqliteSessionService(str(BANCO_SESSOES))
runner = Runner(app=App(name=APP_NAME, root_agent=workflow), session_service=sessoes)
app = FastAPI(title="Esteira de acessos da Nimbus")


class NovoPedido(BaseModel):
    texto: str


class Resposta(BaseModel):
    model_config = ConfigDict(extra="forbid")
    texto: str | None = None
    aprovado: bool | None = None


class RespostaPendencia(BaseModel):
    pendencia_id: str
    resposta: Resposta


def _visao(pedido_id: str) -> dict[str, Any]:
    p = banco.obter(pedido_id)
    return {k: p[k] for k in ("pedido_id", "situacao", "pendencia", "pedido", "acessos")}


async def _executar(pedido_id: str, mensagem: types.Content) -> None:
    """Roda o workflow até concluir ou pausar numa pendência humana."""
    try:
        async for _ in runner.run_async(user_id=USER_ID, session_id=pedido_id, new_message=mensagem):
            pass
    except Exception as erro:  # falha não recuperável (ex.: modelo indisponível)
        log.exception("workflow falhou")
        banco.registrar(pedido_id, "erro", {"tipo": type(erro).__name__, "mensagem": str(erro)[:500]})
        banco.atualizar(pedido_id, situacao="falhou", pendencia=None, erro=str(erro)[:500])
    if banco.obter(pedido_id)["situacao"] == "processando":  # nunca devolve o estado interno
        banco.registrar(pedido_id, "erro", {"mensagem": "workflow terminou sem concluir nem pausar"})
        banco.atualizar(pedido_id, situacao="falhou", erro="workflow terminou sem concluir nem pausar")


@app.post("/pedidos", status_code=201)
async def abrir_pedido(corpo: NovoPedido) -> dict[str, Any]:
    pedido_id = str(uuid.uuid4())
    banco.criar_pedido(pedido_id)
    banco.registrar(pedido_id, "pedido_recebido", {"texto": corpo.texto})
    await sessoes.create_session(app_name=APP_NAME, user_id=USER_ID, session_id=pedido_id)
    await _executar(pedido_id, types.Content(role="user", parts=[types.Part(text=corpo.texto)]))
    return _visao(pedido_id)


@app.post("/pedidos/{pedido_id}/respostas")
async def responder(pedido_id: str, corpo: RespostaPendencia) -> dict[str, Any]:
    pedido = banco.obter(pedido_id)
    if pedido is None:
        raise HTTPException(404, "pedido não encontrado")
    pendencia = pedido["pendencia"]
    if pendencia is None or pendencia["id"] != corpo.pendencia_id:
        raise HTTPException(409, "não existe pendência com esse id nesse pedido")
    if pendencia["tipo"] == "aprovacao":
        if corpo.resposta.aprovado is None:
            raise HTTPException(422, "a resposta de aprovação exige {\"aprovado\": true|false}")
        resposta = {"aprovado": corpo.resposta.aprovado}
        banco.registrar(pedido_id, "decisao_gestor", {"pendencia_id": pendencia["id"], **resposta})
    else:
        if not corpo.resposta.texto:
            raise HTTPException(422, "a resposta de dado faltante exige {\"texto\": \"...\"}")
        resposta = {"texto": corpo.resposta.texto}
        banco.registrar(pedido_id, "resposta_rh", {"pendencia_id": pendencia["id"], **resposta})
    banco.atualizar(pedido_id, situacao="processando", pendencia=None)  # consome a pendência: reenvio vira 409
    mensagem = types.Content(role="user", parts=[create_request_input_response(pendencia["id"], resposta)])
    await _executar(pedido_id, mensagem)
    return _visao(pedido_id)


@app.get("/pedidos/{pedido_id}")
async def consultar_pedido(pedido_id: str) -> dict[str, Any]:
    if banco.obter(pedido_id) is None:
        raise HTTPException(404, "pedido não encontrado")
    return _visao(pedido_id)


@app.get("/pedidos/{pedido_id}/trilha")
async def consultar_trilha(pedido_id: str) -> list[dict[str, Any]]:
    if banco.obter(pedido_id) is None:
        raise HTTPException(404, "pedido não encontrado")
    return banco.trilha(pedido_id)


def main() -> None:
    uvicorn.run(app, host="0.0.0.0", port=8000)


if __name__ == "__main__":
    main()
