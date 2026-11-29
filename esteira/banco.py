"""Persistência local (SQLite): projeção do pedido para a API e trilha de auditoria.

O estado interno do workflow (retomada) fica no SessionService do ADK; aqui
ficam só os dados que a API devolve e a trilha consultável.
"""

import json
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any

from esteira.config import BANCO_APP

_lock = threading.Lock()
_con = sqlite3.connect(BANCO_APP, check_same_thread=False)
_con.row_factory = sqlite3.Row
_con.executescript(
    """
    CREATE TABLE IF NOT EXISTS pedidos (
        id TEXT PRIMARY KEY, situacao TEXT NOT NULL, pedido TEXT NOT NULL DEFAULT '{}',
        pendencia TEXT, criados TEXT NOT NULL DEFAULT '[]', revogados TEXT NOT NULL DEFAULT '[]',
        erro TEXT);
    CREATE TABLE IF NOT EXISTS trilha (
        seq INTEGER PRIMARY KEY AUTOINCREMENT, pedido_id TEXT NOT NULL,
        horario TEXT NOT NULL, etapa TEXT NOT NULL, detalhe TEXT NOT NULL);
    CREATE INDEX IF NOT EXISTS trilha_pedido ON trilha (pedido_id, seq);
    """
)


def _agora() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def criar_pedido(pedido_id: str) -> None:
    with _lock, _con:
        _con.execute("INSERT INTO pedidos (id, situacao) VALUES (?, 'processando')", (pedido_id,))


def atualizar(pedido_id: str, **campos: Any) -> None:
    """Atualiza colunas do pedido; dict/list são gravados como JSON."""
    valores = {k: (json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v) for k, v in campos.items()}
    sets = ", ".join(f"{k} = ?" for k in valores)
    with _lock, _con:
        _con.execute(f"UPDATE pedidos SET {sets} WHERE id = ?", (*valores.values(), pedido_id))


def adicionar_acesso(pedido_id: str, coluna: str, item: dict[str, str]) -> None:
    assert coluna in ("criados", "revogados")
    with _lock, _con:
        atual = json.loads(_con.execute(f"SELECT {coluna} FROM pedidos WHERE id = ?", (pedido_id,)).fetchone()[0])
        if item not in atual:
            atual.append(item)
            _con.execute(f"UPDATE pedidos SET {coluna} = ? WHERE id = ?", (json.dumps(atual, ensure_ascii=False), pedido_id))


def obter(pedido_id: str) -> dict[str, Any] | None:
    with _lock:
        linha = _con.execute("SELECT * FROM pedidos WHERE id = ?", (pedido_id,)).fetchone()
    if linha is None:
        return None
    return {
        "pedido_id": linha["id"],
        "situacao": linha["situacao"],
        "pendencia": json.loads(linha["pendencia"]) if linha["pendencia"] else None,
        "pedido": json.loads(linha["pedido"]),
        "acessos": {"criados": json.loads(linha["criados"]), "revogados": json.loads(linha["revogados"])},
        "erro": linha["erro"],
    }


def registrar(pedido_id: str, etapa: str, detalhe: Any) -> None:
    with _lock, _con:
        _con.execute(
            "INSERT INTO trilha (pedido_id, horario, etapa, detalhe) VALUES (?, ?, ?, ?)",
            (pedido_id, _agora(), etapa, json.dumps(detalhe, ensure_ascii=False, default=str)),
        )


def trilha(pedido_id: str) -> list[dict[str, Any]]:
    with _lock:
        linhas = _con.execute("SELECT * FROM trilha WHERE pedido_id = ? ORDER BY seq", (pedido_id,)).fetchall()
    return [{"horario": r["horario"], "etapa": r["etapa"], "detalhe": json.loads(r["detalhe"])} for r in linhas]
