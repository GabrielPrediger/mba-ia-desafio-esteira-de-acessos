"""Garantia 3 — cada acesso acontece uma vez só, mesmo com os sistemas falhando.

Cliente HTTP para os quatro sistemas simulados da Nimbus
(``uv run nimbus-sistemas``, em ``http://localhost:8100``). Cada sistema
trata duplicidade de um jeito diferente (ver ``nimbus/sistemas.py``, que é
só consultado por HTTP aqui — nunca importado), e é aqui que a diferença é
respeitada:

- **E-mail**: ``POST /email/contas`` responde ``409`` quando a conta já
  existe. Uma resposta ``409`` numa tentativa de criação é tratada como
  sucesso (o objetivo — a conta existir — já estava cumprido), nunca como
  erro a propagar.
- **GitHub**: ``PUT`` é idempotente por natureza (o servidor garante que
  repetir a chamada não duplica nada), então basta repetir em caso de falha
  transitória.
- **Chat**: ``POST`` sempre cria um registro novo, a menos que o cabeçalho
  ``Idempotency-Key`` seja enviado — aí a repetição com a mesma chave
  devolve o registro anterior. Por isso toda chamada ao chat aqui carrega
  uma chave estável, derivada do pedido, do canal e da pessoa, igual em
  todas as tentativas.
- **Nuvem**: não existe chave de idempotência nenhuma — toda chamada cria
  uma atribuição nova, com id próprio. Por isso, antes de criar e antes de
  cada nova tentativa, o código consulta ``GET /nuvem/papeis?email=...`` e
  só chama o ``POST`` se a atribuição ainda não existir. Isso cobre inclusive
  o caso em que o modo ``grava_e_falha`` grava e devolve erro mesmo assim: a
  tentativa seguinte enxerga a atribuição já criada antes de repetir.

Toda escrita passa por :func:`_com_retentativas`, que tenta de novo diante de
erro de conexão ou dos status ``503``/``504`` que os sistemas simulados usam
para representar indisponibilidade e "grava e falha".
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

import httpx

logger = logging.getLogger("agente.sistemas_client")

BASE_URL_PADRAO = "http://localhost:8100"
STATUS_RETENTAVEIS = {503, 504}
MAX_TENTATIVAS = 6
ESPERA_INICIAL_S = 0.3
FATOR_BACKOFF = 2.0
ESPERA_MAXIMA_S = 5.0


@dataclass(frozen=True)
class ResultadoAcesso:
    """Um item de acesso concedido ou revogado, pronto para a trilha/resposta."""

    sistema: str
    recurso: str
    efeito: str  # "criado" | "ja_existia" | "removido" | "nao_encontrado"

    def como_dict(self) -> dict:
        return {"sistema": self.sistema, "recurso": self.recurso, "efeito": self.efeito}


class ClienteSistemas:
    """Cliente assíncrono para os quatro sistemas simulados da Nimbus."""

    def __init__(self, base_url: str = BASE_URL_PADRAO, timeout_s: float = 30.0) -> None:
        self._cliente = httpx.AsyncClient(base_url=base_url, timeout=timeout_s)

    async def fechar(self) -> None:
        await self._cliente.aclose()

    async def __aenter__(self) -> "ClienteSistemas":
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.fechar()

    # --- infraestrutura de retentativa -----------------------------------

    async def _com_retentativas(self, chamada):
        """Repete ``chamada`` diante de erro de conexão ou 503/504.

        ``chamada`` é uma função assíncrona sem argumentos que devolve uma
        ``httpx.Response``. Qualquer outro status (incluindo 409/404, que os
        sistemas usam para dizer "o efeito já existe") é devolvido direto,
        sem retentativa — essa resposta é informação, não falha.
        """
        espera = ESPERA_INICIAL_S
        for tentativa in range(1, MAX_TENTATIVAS + 1):
            erro: Exception | None = None
            resposta: httpx.Response | None = None
            try:
                resposta = await chamada()
            except (httpx.ConnectError, httpx.ReadTimeout, httpx.RemoteProtocolError) as e:
                erro = e
                logger.warning("falha de conexão (tentativa %s): %s", tentativa, e)
            else:
                if resposta.status_code not in STATUS_RETENTAVEIS:
                    return resposta
                logger.warning(
                    "sistema respondeu %s (tentativa %s)", resposta.status_code, tentativa
                )

            ultima_tentativa = tentativa == MAX_TENTATIVAS
            if ultima_tentativa:
                if erro is not None:
                    raise erro
                return resposta  # último 503/504, depois de esgotar as tentativas
            await asyncio.sleep(espera)
            espera = min(espera * FATOR_BACKOFF, ESPERA_MAXIMA_S)
        raise AssertionError("inalcançável")

    # --- e-mail: recusa duplicado -----------------------------------------

    async def criar_conta_email(self, email: str) -> ResultadoAcesso:
        async def chamada() -> httpx.Response:
            return await self._cliente.post("/email/contas", json={"email": email})

        resposta = await self._com_retentativas(chamada)
        # 201 = criado agora; 409 = já existia — ambos significam que o
        # objetivo (a conta existir) está cumprido, então nenhum dos dois é erro.
        if resposta.status_code in (201, 409):
            efeito = "criado" if resposta.status_code == 201 else "ja_existia"
            return ResultadoAcesso("email", email, efeito)
        resposta.raise_for_status()
        raise AssertionError("inalcançável")

    async def remover_conta_email(self, email: str) -> ResultadoAcesso:
        async def chamada() -> httpx.Response:
            return await self._cliente.delete(f"/email/contas/{email}")

        resposta = await self._com_retentativas(chamada)
        if resposta.status_code in (204, 404):
            efeito = "removido" if resposta.status_code == 204 else "nao_encontrado"
            return ResultadoAcesso("email", email, efeito)
        resposta.raise_for_status()
        raise AssertionError("inalcançável")

    # --- github: idempotente por natureza ----------------------------------

    async def adicionar_membro_github(self, time: str, email: str) -> ResultadoAcesso:
        async def chamada() -> httpx.Response:
            return await self._cliente.put(f"/github/times/{time}/membros/{email}")

        resposta = await self._com_retentativas(chamada)
        resposta.raise_for_status()
        corpo = resposta.json()
        efeito = "ja_existia" if corpo.get("ja_era_membro") else "criado"
        return ResultadoAcesso("github", f"{time}:{email}", efeito)

    async def remover_membro_github(self, time: str, email: str) -> ResultadoAcesso:
        async def chamada() -> httpx.Response:
            return await self._cliente.delete(f"/github/times/{time}/membros/{email}")

        resposta = await self._com_retentativas(chamada)
        resposta.raise_for_status()  # a rota sempre responde 204
        return ResultadoAcesso("github", f"{time}:{email}", "removido")

    # --- chat: duplica sem Idempotency-Key ---------------------------------

    @staticmethod
    def _chave_idempotencia_chat(pedido_id: str, canal: str, email: str) -> str:
        return f"{pedido_id}:{canal}:{email}"

    async def adicionar_membro_chat(
        self, pedido_id: str, canal: str, email: str
    ) -> ResultadoAcesso:
        chave = self._chave_idempotencia_chat(pedido_id, canal, email)

        async def chamada() -> httpx.Response:
            return await self._cliente.post(
                f"/chat/canais/{canal}/membros",
                json={"email": email},
                headers={"Idempotency-Key": chave},
            )

        resposta = await self._com_retentativas(chamada)
        resposta.raise_for_status()
        efeito = "ja_existia" if resposta.status_code == 200 else "criado"
        return ResultadoAcesso("chat", f"{canal}:{email}", efeito)

    async def remover_membro_chat(self, canal: str, email: str) -> ResultadoAcesso:
        async def chamada() -> httpx.Response:
            return await self._cliente.delete(f"/chat/canais/{canal}/membros/{email}")

        resposta = await self._com_retentativas(chamada)
        resposta.raise_for_status()  # a rota sempre responde 204
        return ResultadoAcesso("chat", f"{canal}:{email}", "removido")

    # --- nuvem: sem chave de idempotência nenhuma --------------------------

    async def _papel_ja_atribuido(self, email: str, papel: str) -> bool:
        resposta = await self._cliente.get("/nuvem/papeis", params={"email": email})
        resposta.raise_for_status()
        atribuicoes = resposta.json().get("atribuicoes", [])
        return any(a["papel"] == papel for a in atribuicoes)

    async def atribuir_papel_nuvem(self, email: str, papel: str) -> ResultadoAcesso:
        # Verifica antes de criar: cobre o caso comum (acesso já existe).
        if await self._papel_ja_atribuido(email, papel):
            return ResultadoAcesso("nuvem", f"{email}:{papel}", "ja_existia")

        async def chamada() -> httpx.Response:
            return await self._cliente.post("/nuvem/papeis", json={"email": email, "papel": papel})

        espera = ESPERA_INICIAL_S
        for tentativa in range(1, MAX_TENTATIVAS + 1):
            # Antes de cada tentativa (inclusive a primeira), reconfirma que o
            # papel ainda não existe: uma tentativa anterior pode ter gravado
            # o efeito mesmo tendo respondido 503/504 (modo "grava_e_falha").
            if tentativa > 1 and await self._papel_ja_atribuido(email, papel):
                return ResultadoAcesso("nuvem", f"{email}:{papel}", "ja_existia")
            try:
                resposta = await chamada()
            except (httpx.ConnectError, httpx.ReadTimeout, httpx.RemoteProtocolError):
                if tentativa == MAX_TENTATIVAS:
                    raise
                await asyncio.sleep(espera)
                espera = min(espera * FATOR_BACKOFF, ESPERA_MAXIMA_S)
                continue
            if resposta.status_code not in STATUS_RETENTAVEIS:
                resposta.raise_for_status()
                return ResultadoAcesso("nuvem", f"{email}:{papel}", "criado")
            if tentativa == MAX_TENTATIVAS:
                # Última checagem: se o "grava_e_falha" da última tentativa
                # aplicou o efeito, trata como sucesso em vez de propagar erro.
                if await self._papel_ja_atribuido(email, papel):
                    return ResultadoAcesso("nuvem", f"{email}:{papel}", "ja_existia")
                resposta.raise_for_status()
            await asyncio.sleep(espera)
            espera = min(espera * FATOR_BACKOFF, ESPERA_MAXIMA_S)
        raise AssertionError("inalcançável")

    async def remover_atribuicoes_nuvem(self, email: str) -> list[ResultadoAcesso]:
        """Remove TODAS as atribuições de nuvem da pessoa (desligamento).

        Consulta o estado atual em vez de supor quais papéis a política daria,
        porque uma atribuição pode ter sido duplicada por uma falha anterior
        e precisa sumir inteira mesmo assim.
        """
        resposta = await self._cliente.get("/nuvem/papeis", params={"email": email})
        resposta.raise_for_status()
        atribuicoes = resposta.json().get("atribuicoes", [])
        resultados = []
        for atribuicao in atribuicoes:

            async def chamada(id_atribuicao: str = atribuicao["id"]) -> httpx.Response:
                return await self._cliente.delete(f"/nuvem/papeis/{id_atribuicao}")

            resp = await self._com_retentativas(chamada)
            if resp.status_code not in (204, 404):
                resp.raise_for_status()
            resultados.append(
                ResultadoAcesso("nuvem", f"{email}:{atribuicao['papel']}", "removido")
            )
        return resultados
