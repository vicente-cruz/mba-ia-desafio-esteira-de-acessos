"""Política de acessos: a única autoridade sobre o que cada pessoa recebe.

Tudo aqui é determinístico e lê `dados/politica.json`. Um acesso é uma tupla
(sistema, recurso), por exemplo ("github", "plataforma").
"""

import json
import re
import unicodedata

from esteira.config import CAMINHO_POLITICA

Acesso = tuple[str, str]
CHAVES = (("github", "times_github"), ("chat", "canais"), ("nuvem", "papeis_nuvem"))


def _politica() -> dict:
    return json.loads(CAMINHO_POLITICA.read_text(encoding="utf-8"))


def _sem_repetir(itens: list) -> list:
    return list(dict.fromkeys(itens))


def calcular_acessos(time: str, nivel: str) -> list[Acesso]:
    """União de `todos`, do bloco do time e do bloco do nível, sem repetições."""
    p = _politica()
    camadas = (p.get("todos", {}), p.get("por_time", {}).get(time, {}), p.get("por_nivel", {}).get(nivel, {}))
    acessos: list[Acesso] = []
    if any(c.get("email") for c in camadas):
        acessos.append(("email", "conta"))
    for sistema, chave in CHAVES:
        acessos += [(sistema, r) for c in camadas for r in c.get(chave, [])]
    return _sem_repetir(acessos)


def separar_sensiveis(acessos: list[Acesso]) -> tuple[list[Acesso], list[Acesso]]:
    """Devolve (não sensíveis, sensíveis) conforme o bloco `sensiveis` da política."""
    sens = _politica().get("sensiveis", {})
    marcados = {(s, r) for s, chave in CHAVES for r in sens.get(chave, [])}
    return [a for a in acessos if a not in marcados], [a for a in acessos if a in marcados]


def recursos_da_politica(sistema: str) -> list[str]:
    """Todo recurso do sistema citado em qualquer bloco da política (usado no desligamento)."""
    p = _politica()
    chave = dict((s, c) for s, c in CHAVES)[sistema]
    blocos = [p.get("todos", {}), *p.get("por_time", {}).values(), *p.get("por_nivel", {}).values()]
    return _sem_repetir([r for b in blocos for r in b.get(chave, [])])


def _sem_acento(texto: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", texto) if not unicodedata.combining(c))


def email_da_pessoa(nome: str) -> str:
    """Primeiro nome + último sobrenome, minúsculas, sem acentos, @nimbus.dev."""
    partes = _sem_acento(nome).lower().split()
    partes = [re.sub(r"[^a-z0-9-]", "", p) for p in partes]
    return f"{partes[0]}.{partes[-1]}@nimbus.dev"
