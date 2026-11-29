"""Consultas ao diretório da Nimbus, sempre pelo servidor MCP."""

import json
from typing import Any

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from esteira.config import DIRETORIO_URL


async def consultar(ferramenta: str, **argumentos: Any) -> dict[str, Any]:
    async with streamablehttp_client(DIRETORIO_URL) as (leitura, escrita, _):
        async with ClientSession(leitura, escrita) as sessao:
            await sessao.initialize()
            resultado = await sessao.call_tool(ferramenta, argumentos)
    if resultado.isError:
        raise RuntimeError(f"MCP {ferramenta} falhou: {resultado.content}")
    if resultado.structuredContent is not None:
        return resultado.structuredContent
    return json.loads(resultado.content[0].text)
