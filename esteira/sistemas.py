"""Cliente assíncrono dos quatro sistemas da Nimbus, com idempotência por sistema.

Regra geral: falha transitória (timeout, 5xx) é ambígua, porque o sistema pode
ter gravado antes de falhar. Por isso, antes de repetir qualquer escrita que
não seja naturalmente idempotente, o estado real é consultado (reconciliação).

- e-mail: 409 significa "já existe"; após falha ambígua consulta a lista.
- GitHub: PUT é idempotente, repete direto.
- chat: Idempotency-Key estável por operação lógica, igual em todas as tentativas.
- nuvem: sem chave; GET do estado real antes de CADA POST.
- remoções: consulta o estado, remove, e repete até a consulta confirmar a ausência.

Nenhuma decisão aqui depende do modelo.
"""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from esteira import banco
from esteira.config import SISTEMAS_URL

TENTATIVAS = 8
ESPERA_S = 0.3


class ErroDefinitivo(Exception):
    """Falha que repetir não resolve (resposta inesperada ou tentativas esgotadas)."""


class Nimbus:
    def __init__(self, pedido_id: str) -> None:
        self.pedido_id = pedido_id
        self.http = httpx.AsyncClient(base_url=SISTEMAS_URL, timeout=httpx.Timeout(20.0))

    async def fechar(self) -> None:
        await self.http.aclose()

    def _log(self, etapa: str, **detalhe: Any) -> None:
        banco.registrar(self.pedido_id, etapa, detalhe)

    async def _req(self, sistema: str, operacao: str, alvo: str, metodo: str, caminho: str, tentativa: int, **kw: Any):
        """Uma chamada HTTP. Devolve (status|None, corpo|None) e registra na trilha."""
        try:
            r = await self.http.request(metodo, caminho, **kw)
            try:
                corpo = r.json() if r.content else None
            except ValueError:
                corpo = None
            self._log(f"{sistema}.{operacao}", alvo=alvo, tentativa=tentativa, status=r.status_code)
            return r.status_code, corpo
        except httpx.HTTPError as erro:
            self._log(f"{sistema}.{operacao}", alvo=alvo, tentativa=tentativa, status=None, erro=type(erro).__name__)
            return None, None

    @staticmethod
    def _transitorio(status: int | None) -> bool:
        return status is None or status >= 500 or status == 429

    # Consultas de estado real (não são afetadas pelas falhas simuladas)

    async def _get(self, sistema: str, alvo: str, caminho: str, **kw: Any) -> Any | None:
        status, corpo = await self._req(sistema, "consultar", alvo, "GET", caminho, 0, **kw)
        return corpo if status == 200 else None

    async def _contas(self) -> list[str] | None:
        corpo = await self._get("email", "*", "/email/contas")
        return None if corpo is None else corpo["contas"]

    async def _membros_github(self, time: str) -> list[str] | None:
        corpo = await self._get("github", time, f"/github/times/{time}/membros")
        return None if corpo is None else corpo["membros"]

    async def _registros_chat(self, canal: str) -> list[dict] | None:
        corpo = await self._get("chat", canal, f"/chat/canais/{canal}/membros")
        return None if corpo is None else corpo["registros"]

    async def _atribuicoes(self, email: str) -> list[dict] | None:
        corpo = await self._get("nuvem", email, "/nuvem/papeis", params={"email": email})
        return None if corpo is None else corpo["atribuicoes"]

    # Provisionamento

    async def criar_email(self, email: str) -> str:
        for n in range(1, TENTATIVAS + 1):
            status, _ = await self._req("email", "criar_conta", email, "POST", "/email/contas", n, json={"email": email})
            if status == 201:
                return "criado"
            if status == 409:
                return "ja_existia"
            if not self._transitorio(status):
                raise ErroDefinitivo(f"e-mail: resposta inesperada {status}")
            if email in (await self._contas() or []):
                self._log("email.reconciliacao", alvo=email, resultado="conta existe, não repete o POST")
                return "reconciliado"
            await asyncio.sleep(ESPERA_S)
        raise ErroDefinitivo("e-mail: tentativas esgotadas")

    async def adicionar_github(self, time: str, email: str) -> str:
        for n in range(1, TENTATIVAS + 1):
            status, corpo = await self._req(
                "github", "adicionar_membro", f"{time}:{email}", "PUT", f"/github/times/{time}/membros/{email}", n
            )
            if status == 200:
                return "ja_existia" if corpo and corpo.get("ja_era_membro") else "criado"
            if not self._transitorio(status):
                raise ErroDefinitivo(f"github: resposta inesperada {status}")
            await asyncio.sleep(ESPERA_S)
        raise ErroDefinitivo("github: tentativas esgotadas")

    async def adicionar_chat(self, canal: str, email: str) -> str:
        chave = f"{self.pedido_id}:chat:{canal}:{email}"  # estável: a mesma em todas as tentativas
        for n in range(1, TENTATIVAS + 1):
            status, _ = await self._req(
                "chat", "adicionar_membro", f"{canal}:{email}", "POST", f"/chat/canais/{canal}/membros", n,
                json={"email": email}, headers={"Idempotency-Key": chave},
            )
            if status == 201:
                return "criado"
            if status == 200:
                return "ja_existia"
            if not self._transitorio(status):
                raise ErroDefinitivo(f"chat: resposta inesperada {status}")
            await asyncio.sleep(ESPERA_S)
        raise ErroDefinitivo("chat: tentativas esgotadas")

    async def atribuir_papel(self, email: str, papel: str) -> str:
        for n in range(1, TENTATIVAS + 1):
            atuais = await self._atribuicoes(email)  # estado real antes de cada POST
            if atuais is None:
                await asyncio.sleep(ESPERA_S)
                continue
            if any(a["papel"] == papel for a in atuais):
                if n > 1:
                    self._log("nuvem.reconciliacao", alvo=f"{email}:{papel}", resultado="atribuição existe, não repete o POST")
                return "reconciliado" if n > 1 else "ja_existia"
            status, _ = await self._req(
                "nuvem", "atribuir_papel", f"{email}:{papel}", "POST", "/nuvem/papeis", n, json={"email": email, "papel": papel}
            )
            if status == 201:
                return "criado"
            if not self._transitorio(status):
                raise ErroDefinitivo(f"nuvem: resposta inesperada {status}")
            await asyncio.sleep(ESPERA_S)
        raise ErroDefinitivo("nuvem: tentativas esgotadas")

    # Revogação: consulta, remove e repete até a consulta confirmar a ausência

    async def _revogar(
        self,
        rotulo: str,
        consulta: Callable[[], Awaitable[Any]],
        remover: Callable[[int], Awaitable[None]],
    ) -> bool:
        """Devolve True se havia algo a remover. A saída só ocorre com a ausência confirmada."""
        havia = False
        for n in range(1, TENTATIVAS + 1):
            presente = await consulta()
            if presente is None:  # consulta falhou
                await asyncio.sleep(ESPERA_S)
                continue
            if not presente:
                if havia:
                    self._log("revogacao.confirmada", alvo=rotulo)
                return havia
            havia = True
            await remover(n)
        raise ErroDefinitivo(f"{rotulo}: remoção não confirmada")

    async def revogar_email(self, email: str) -> bool:
        async def consulta():
            contas = await self._contas()
            return None if contas is None else email in contas

        async def remover(n: int):
            await self._req("email", "remover_conta", email, "DELETE", f"/email/contas/{email}", n)

        return await self._revogar(f"email:{email}", consulta, remover)

    async def revogar_github(self, time: str, email: str) -> bool:
        async def consulta():
            membros = await self._membros_github(time)
            return None if membros is None else email in membros

        async def remover(n: int):
            await self._req("github", "remover_membro", f"{time}:{email}", "DELETE", f"/github/times/{time}/membros/{email}", n)

        return await self._revogar(f"github:{time}", consulta, remover)

    async def revogar_chat(self, canal: str, email: str) -> bool:
        async def consulta():
            regs = await self._registros_chat(canal)
            return None if regs is None else any(r["email"] == email for r in regs)

        async def remover(n: int):
            await self._req("chat", "remover_membro", f"{canal}:{email}", "DELETE", f"/chat/canais/{canal}/membros/{email}", n)

        return await self._revogar(f"chat:{canal}", consulta, remover)

    async def revogar_atribuicao(self, email: str, atribuicao: dict) -> bool:
        async def consulta():
            atuais = await self._atribuicoes(email)
            return None if atuais is None else any(a["id"] == atribuicao["id"] for a in atuais)

        async def remover(n: int):
            await self._req("nuvem", "remover_atribuicao", atribuicao["id"], "DELETE", f"/nuvem/papeis/{atribuicao['id']}", n)

        return await self._revogar(f"nuvem:{atribuicao['papel']}", consulta, remover)

    async def revogar_nuvem_da_pessoa(self, email: str) -> list[str]:
        """Remove todas as atribuições da pessoa. Só termina após uma LEITURA VÁLIDA mostrar lista vazia.

        Leitura malsucedida (None) nunca é tratada como "sem atribuições": repete e, esgotadas
        as tentativas, levanta ErroDefinitivo, o que faz o pedido terminar como `falhou`.
        """
        revogados: list[str] = []
        for _ in range(TENTATIVAS):
            atuais = await self._atribuicoes(email)
            if atuais is None:
                await asyncio.sleep(ESPERA_S)
                continue
            pendentes = [a for a in atuais if a["email"] == email]
            if not pendentes:
                return revogados
            for a in pendentes:
                if await self.revogar_atribuicao(email, a):
                    revogados.append(f"{a['papel']} ({a['id']})")
        raise ErroDefinitivo("nuvem: ausência de atribuições não confirmada")
