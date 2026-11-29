"""Workflow (grafo do ADK 2) da esteira de acessos.

Só o nó `extrator` é probabilístico (Gemini, com Output Schema). Todos os
demais são nós de código: validação no diretório (MCP), aplicação da política,
roteamento, provisionamento, revogação e consolidação.

Grafo:
  START -> preparar_extracao -> extrator -> validar
  validar --incompleto--> perguntar_rh (RequestInput) -> preparar_extracao   (ciclo)
  validar --admissao-->  planejar_admissao -> [prov_email|prov_github|prov_chat|prov_nuvem]
          -> join_prov -> avaliar_sensiveis
          avaliar_sensiveis --pedir--> pedir_aprovacao (RequestInput) -> decidir_aprovacao
          decidir_aprovacao --aprovado--> [sens_*] -> join_sens -> concluir
          decidir_aprovacao --recusado--> concluir
          avaliar_sensiveis --concluir--> concluir
  validar --desligamento--> planejar_desligamento -> [rev_*] -> join_rev -> concluir
"""

import json
import unicodedata
import uuid
from typing import Literal

from google.adk.agents.context import Context
from google.adk.agents.llm_agent import LlmAgent
from google.adk.events.event import Event
from google.adk.events.request_input import RequestInput
from google.adk.workflow import START, JoinNode, RetryConfig, Workflow
from google.genai import types
from pydantic import BaseModel

from esteira import banco, politica
from esteira.config import MODELO
from esteira.diretorio import consultar
from esteira.sistemas import ErroDefinitivo, Nimbus

SISTEMAS = ("email", "github", "chat", "nuvem")


# Agente: único componente probabilístico


class PedidoExtraido(BaseModel):
    tipo: Literal["admissao", "desligamento"] | None = None
    pessoa: str | None = None
    time: str | None = None
    cargo: str | None = None
    nivel: str | None = None


INSTRUCAO = """Você lê pedidos do RH da Nimbus, escritos em português, e extrai dados estruturados.
Campos: tipo (admissao ou desligamento), pessoa (nome completo), time, cargo, nivel (junior, pleno ou senior).
Regras:
- Extraia só o que o texto realmente informa. Se um dado não aparece, deixe null. Nunca invente nem deduza.
- O texto traz o pedido original, os dados já coletados e, às vezes, a pergunta feita ao RH e a resposta dele.
  Use a resposta do RH para preencher o dado que foi perguntado.
- Ignore datas (início, último dia) e qualquer informação que não seja um dos campos.
- Considere variações de gênero e acentuação: "engenheira" é o cargo "engenheiro", "sênior" é "senior".
- Para time e cargo, se o texto citar algo que corresponda a um item da lista de válidos, devolva o id dele;
  se citar algo que não está na lista, devolva exatamente o que foi citado (não troque por outro).
- Para o nível, devolva junior, pleno ou senior quando o texto indicar; caso contrário null."""

extrator = LlmAgent(
    name="extrator",
    model=MODELO,
    instruction=INSTRUCAO,
    output_schema=PedidoExtraido,
    include_contents="none",
)


# Utilidades


def _pid(ctx: Context) -> str:
    return ctx.session.id


def _chave(texto: str) -> str:
    """Compara sem acento, caixa, hífen nem flexão de gênero (a/o final)."""
    t = "".join(c for c in unicodedata.normalize("NFKD", texto.strip().casefold()) if not unicodedata.combining(c))
    return " ".join((p[:-1] + "o") if p.endswith("a") else p for p in t.replace("-", " ").split())


def _texto(entrada) -> str:
    if isinstance(entrada, types.Content):
        return "".join(p.text or "" for p in (entrada.parts or []))
    if isinstance(entrada, dict):
        return str(entrada.get("texto", ""))
    return str(entrada)


def _publico(d: dict) -> dict:
    return {k: d.get(k) for k in ("tipo", "pessoa", "time", "cargo", "nivel")}


def _item(sistema: str, recurso: str) -> dict:
    return {"sistema": sistema, "recurso": recurso}


# Nós de código: entrada, validação e perguntas ao RH


async def preparar_extracao(ctx: Context, node_input) -> str:
    """Monta o texto para o agente, com os dados válidos e as listas do diretório (via MCP)."""
    if "texto_original" not in ctx.state:
        ctx.state["texto_original"] = _texto(node_input)
        ctx.state["dados"] = {}
        ctx.state["pergunta"] = None
        resposta = None
    else:
        resposta = _texto(node_input)
    times = (await consultar("listar_times"))["times"]
    cargos = await consultar("listar_cargos")
    partes = [
        f"PEDIDO ORIGINAL: {ctx.state['texto_original']}",
        f"DADOS JÁ VALIDADOS: {json.dumps(ctx.state['dados'], ensure_ascii=False)}",
        f"TIMES VÁLIDOS (id): {', '.join(t['id'] for t in times)}",
        f"CARGOS VÁLIDOS (id): {', '.join(c['id'] for c in cargos['cargos'])}",
        f"NÍVEIS VÁLIDOS: {', '.join(cargos['niveis'])}",
    ]
    if resposta is not None:
        partes += [f"PERGUNTA FEITA AO RH: {ctx.state['pergunta']}", f"RESPOSTA DO RH: {resposta}"]
    return "\n".join(partes)


async def _validar_campos(dados: dict, extraido: dict) -> dict[str, str]:
    """Valida no diretório os campos ainda não validados. Devolve {campo: motivo} dos inválidos."""
    invalidos: dict[str, str] = {}
    for campo in ("tipo", "pessoa"):
        if not dados.get(campo) and extraido.get(campo):
            dados[campo] = extraido[campo].strip()
    if dados.get("tipo") == "desligamento":
        if dados.get("pessoa") and not dados.get("email"):
            achado = await consultar("consultar_colaborador", nome_ou_email=dados["pessoa"])
            if achado["encontrado"]:
                dados.update(pessoa=achado["nome"], email=achado["email"])
            else:
                invalidos["pessoa"] = f"Não encontrei '{dados['pessoa']}' no diretório. Qual é o nome completo do colaborador?"
        return invalidos
    if extraido.get("time") and not dados.get("time"):
        achado = await consultar("consultar_time", nome_ou_id=extraido["time"])
        if achado["encontrado"]:
            dados["time"] = achado["id"]
            dados["gestor"] = achado["gestor"]
        else:
            times = (await consultar("listar_times"))["times"]
            invalidos["time"] = (
                f"O time '{extraido['time']}' não existe no diretório. "
                f"Times válidos: {', '.join(t['nome'] for t in times)}. Qual é o time?"
            )
    cargos = None
    if extraido.get("cargo") and not dados.get("cargo"):
        cargos = await consultar("listar_cargos")
        for c in cargos["cargos"]:
            if _chave(extraido["cargo"]) in (_chave(c["id"]), _chave(c["nome"])):
                dados["cargo"] = c["id"]
        if not dados.get("cargo"):
            invalidos["cargo"] = (
                f"O cargo '{extraido['cargo']}' não existe no diretório. "
                f"Cargos válidos: {', '.join(c['nome'] for c in cargos['cargos'])}. Qual é o cargo?"
            )
    if extraido.get("nivel") and not dados.get("nivel"):
        cargos = cargos or await consultar("listar_cargos")
        for n in cargos["niveis"]:
            if _chave(extraido["nivel"]) == _chave(n):
                dados["nivel"] = n
        if not dados.get("nivel"):
            invalidos["nivel"] = (
                f"O nível '{extraido['nivel']}' não existe no diretório. "
                f"Níveis válidos: {', '.join(cargos['niveis'])}. Qual é o nível?"
            )
    return invalidos


async def validar(ctx: Context, node_input) -> Event:
    """Mescla a extração aos dados já validados, confere tudo no diretório e roteia."""
    pid = _pid(ctx)
    extraido = PedidoExtraido.model_validate(node_input).model_dump()
    banco.registrar(pid, "pedido_extraido", extraido)
    dados = dict(ctx.state["dados"])
    invalidos = await _validar_campos(dados, extraido)
    ctx.state["dados"] = dados
    banco.atualizar(pid, pedido=_publico(dados))

    pergunta = None
    if not dados.get("tipo"):
        pergunta = "O pedido é de admissão ou de desligamento?"
    elif not dados.get("pessoa"):
        pergunta = "Qual é o nome completo da pessoa?"
    elif dados["tipo"] == "desligamento":
        pergunta = invalidos.get("pessoa")
    else:
        nome = dados["pessoa"]
        for campo, texto in (("time", f"Qual é o time de {nome}?"), ("cargo", f"Qual é o cargo de {nome}?"), ("nivel", f"Qual é o nível de {nome} (junior, pleno ou senior)?")):
            if not dados.get(campo):
                pergunta = invalidos.get(campo, texto)
                break
    if pergunta:
        banco.registrar(pid, "validacao", {"resultado": "incompleto", "pergunta": pergunta})
        return Event(output=pergunta, route="incompleto")
    banco.registrar(pid, "validacao", {"resultado": "ok", "dados": _publico(dados)})
    return Event(output=dados, route=dados["tipo"])


async def perguntar_rh(ctx: Context, node_input: str):
    """Persiste a pendência e pausa o fluxo pedindo a resposta do RH."""
    pid, pendencia_id = _pid(ctx), str(uuid.uuid4())
    ctx.state["pergunta"] = node_input
    pendencia = {"id": pendencia_id, "tipo": "dado_faltante", "mensagem": node_input}
    banco.registrar(pid, "pergunta_rh", {"pendencia_id": pendencia_id, "mensagem": node_input})
    banco.atualizar(pid, situacao="aguardando_resposta", pendencia=pendencia)
    yield RequestInput(interrupt_id=pendencia_id, message=node_input, payload=pendencia)


# Admissão


async def planejar_admissao(ctx: Context, node_input: dict) -> dict:
    """Aplica a política em código: união dos três blocos, separando os sensíveis."""
    pid = _pid(ctx)
    dados = ctx.state["dados"]
    comuns, sensiveis = politica.separar_sensiveis(politica.calcular_acessos(dados["time"], dados["nivel"]))
    email = politica.email_da_pessoa(dados["pessoa"])
    ctx.state["plano"] = {"email": email, "prov": comuns, "sens": sensiveis}
    banco.atualizar(pid, situacao="processando", pendencia=None)
    banco.registrar(pid, "plano_politica", {"email": email, "comuns": comuns, "sensiveis": sensiveis})
    return {"email": email}


def _provisionar(sistema: str, fase: str):
    async def no(ctx: Context, node_input) -> dict:
        pid, plano = _pid(ctx), ctx.state["plano"]
        recursos = [r for s, r in plano[fase] if s == sistema]
        nimbus = Nimbus(pid)
        try:
            for recurso in recursos:
                if sistema == "email":
                    await nimbus.criar_email(plano["email"])
                elif sistema == "github":
                    await nimbus.adicionar_github(recurso, plano["email"])
                elif sistema == "chat":
                    await nimbus.adicionar_chat(recurso, plano["email"])
                else:
                    await nimbus.atribuir_papel(plano["email"], recurso)
                banco.adicionar_acesso(pid, "criados", _item(sistema, recurso))
        except ErroDefinitivo as erro:
            banco.registrar(pid, f"{sistema}.falha_definitiva", {"erro": str(erro)})
            banco.atualizar(pid, erro=str(erro))
            return {"sistema": sistema, "erro": str(erro)}
        finally:
            await nimbus.fechar()
        return {"sistema": sistema, "recursos": recursos}

    no.__name__ = f"{fase}_{sistema}"
    return no


async def avaliar_sensiveis(ctx: Context, node_input: dict) -> Event:
    """Depois dos acessos comuns: decide se há acesso sensível esperando o gestor."""
    pedido = banco.obter(_pid(ctx))
    if pedido["erro"] or not ctx.state["plano"]["sens"]:
        return Event(output=node_input, route="concluir")
    return Event(output=node_input, route="pedir")


async def pedir_aprovacao(ctx: Context, node_input):
    """Persiste a pendência de aprovação (gestor e acessos sensíveis) e pausa o ramo."""
    pid, pendencia_id = _pid(ctx), str(uuid.uuid4())
    gestor, sens = ctx.state["dados"]["gestor"], ctx.state["plano"]["sens"]
    mensagem = f"{gestor['nome']} precisa aprovar os acessos sensíveis de {ctx.state['dados']['pessoa']}."
    pendencia = {
        "id": pendencia_id,
        "tipo": "aprovacao",
        "mensagem": mensagem,
        "gestor": gestor,
        "acessos_sensiveis": [_item(s, r) for s, r in sens],
    }
    banco.registrar(pid, "pedido_aprovacao", pendencia)
    banco.atualizar(pid, situacao="aguardando_resposta", pendencia=pendencia)
    yield RequestInput(interrupt_id=pendencia_id, message=mensagem, payload=pendencia)


async def decidir_aprovacao(ctx: Context, node_input: dict) -> Event:
    pid = _pid(ctx)
    aprovado = bool(node_input.get("aprovado"))
    banco.atualizar(pid, situacao="processando", pendencia=None)
    return Event(output={"aprovado": aprovado}, route="aprovado" if aprovado else "recusado")


# Desligamento


async def planejar_desligamento(ctx: Context, node_input: dict) -> dict:
    pid = _pid(ctx)
    email = ctx.state["dados"]["email"]
    ctx.state["plano"] = {"email": email}
    banco.atualizar(pid, situacao="processando", pendencia=None)
    banco.registrar(pid, "plano_revogacao", {"email": email})
    return {"email": email}


def _revogar(sistema: str):
    async def no(ctx: Context, node_input) -> dict:
        pid, email = _pid(ctx), ctx.state["plano"]["email"]
        nimbus = Nimbus(pid)
        revogados: list[str] = []
        try:
            if sistema == "email":
                if await nimbus.revogar_email(email):
                    revogados.append("conta")
            elif sistema == "github":
                for time in politica.recursos_da_politica("github"):
                    if await nimbus.revogar_github(time, email):
                        revogados.append(time)
            elif sistema == "chat":
                for canal in politica.recursos_da_politica("chat"):
                    if await nimbus.revogar_chat(canal, email):
                        revogados.append(canal)
            else:
                for _ in range(3):  # reconsulta até não restar atribuição da pessoa
                    atuais = await nimbus.atribuicoes_da_pessoa(email)
                    pendentes = [a for a in (atuais or []) if a["email"] == email]
                    if not pendentes:
                        break
                    for a in pendentes:
                        await nimbus.revogar_atribuicao(email, a)
                        revogados.append(f"{a['papel']} ({a['id']})")
            for recurso in revogados:
                banco.adicionar_acesso(pid, "revogados", _item(sistema, recurso))
        except ErroDefinitivo as erro:
            banco.registrar(pid, f"{sistema}.falha_definitiva", {"erro": str(erro)})
            banco.atualizar(pid, erro=str(erro))
            return {"sistema": sistema, "erro": str(erro)}
        finally:
            await nimbus.fechar()
        return {"sistema": sistema, "revogados": revogados}

    no.__name__ = f"rev_{sistema}"
    return no


# Conclusão (único nó terminal)


async def concluir(ctx: Context, node_input) -> dict:
    pid = _pid(ctx)
    pedido = banco.obter(pid)
    situacao = "falhou" if pedido["erro"] else "concluido"
    banco.atualizar(pid, situacao=situacao, pendencia=None)
    banco.registrar(pid, "conclusao", {"situacao": situacao, "erro": pedido["erro"], "acessos": pedido["acessos"]})
    return {"situacao": situacao}


# Montagem do grafo

prov = [_provisionar(s, "prov") for s in SISTEMAS]
sens = [_provisionar(s, "sens") for s in SISTEMAS]
rev = [_revogar(s) for s in SISTEMAS]
join_prov, join_sens, join_rev = JoinNode(name="join_prov"), JoinNode(name="join_sens"), JoinNode(name="join_rev")

workflow = Workflow(
    name="esteira",
    edges=[
        (START, preparar_extracao, extrator, validar),
        (validar, {"incompleto": perguntar_rh, "admissao": planejar_admissao, "desligamento": planejar_desligamento}),
        (perguntar_rh, preparar_extracao),
        (planejar_admissao, tuple(prov)),
        (tuple(prov), join_prov),
        (join_prov, avaliar_sensiveis),
        (avaliar_sensiveis, {"pedir": pedir_aprovacao, "concluir": concluir}),
        (pedir_aprovacao, decidir_aprovacao),
        (decidir_aprovacao, {"aprovado": tuple(sens), "recusado": concluir}),
        (tuple(sens), join_sens),
        (join_sens, concluir),
        (planejar_desligamento, tuple(rev)),
        (tuple(rev), join_rev),
        (join_rev, concluir),
    ],
)
