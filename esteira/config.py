"""Configuração por variáveis de ambiente (.env) e caminhos locais."""

import os
from pathlib import Path

from dotenv import load_dotenv

# Chamadas locais (Nimbus, MCP) nunca passam por proxy corporativo; o Gemini continua usando o proxy do ambiente.
_sem_proxy = {h for h in os.environ.get("NO_PROXY", os.environ.get("no_proxy", "")).split(",") if h} | {"localhost", "127.0.0.1"}
os.environ["NO_PROXY"] = os.environ["no_proxy"] = ",".join(sorted(_sem_proxy))

RAIZ = Path(__file__).resolve().parent.parent
load_dotenv(RAIZ / ".env")

VAR = RAIZ / "var"
VAR.mkdir(exist_ok=True)

CAMINHO_POLITICA = RAIZ / "dados" / "politica.json"
BANCO_APP = VAR / "esteira.db"
BANCO_SESSOES = VAR / "sessoes.db"

SISTEMAS_URL = os.environ.get("NIMBUS_SISTEMAS_URL", "http://localhost:8100")
DIRETORIO_URL = os.environ.get("NIMBUS_DIRETORIO_URL", "http://localhost:8765/mcp")
MODELO = os.environ.get("ESTEIRA_MODELO", "gemini-2.5-flash-lite")

APP_NAME = "esteira"
USER_ID = "rh"
