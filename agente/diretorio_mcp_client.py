"""Cliente MCP do diretório da Nimbus (``uv run nimbus-diretorio``).

O diretório da empresa só pode ser consultado pelo servidor MCP
(``http://localhost:8765/mcp``), nunca lendo ``dados/diretorio.json``
direto — é o próprio enunciado que exige isso, para que cada consulta
fique registrada em ``var/diretorio-consultas.log`` pelo servidor. Este
módulo é o único lugar do projeto que fala com esse servidor.

Cada chamada abre e fecha sua própria sessão MCP (conecta, chama a
ferramenta, desconecta), em vez de manter uma conexão única e persistente.
A primeira versão manteve uma sessão viva, e um teste de ponta a ponta
revelou por que isso não funciona aqui: os nós do workflow da Nimbus
dynamicNode de cada execução rodam em tarefas asyncio diferentes
(o ``Runner`` do ADK cria uma ``asyncio.Task`` por nó), e o transporte
``streamable-http`` do MCP usa um *cancel scope* do ``anyio`` que só pode
ser aberto e fechado dentro da mesma tarefa em que entrou — chamar a
ferramenta a partir de uma tarefa diferente da que abriu a sessão quebra
com ``RuntimeError: Attempted to exit cancel scope in a different task``.
Abrir uma sessão nova por chamada custa um handshake a mais (o fluxo faz
poucas consultas por pedido, então o custo é desprezível) e elimina o
problema por completo.
"""

from __future__ import annotations

import json
import unicodedata
from typing import Any

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

URL_PADRAO = "http://localhost:8765/mcp"


def _normalizar(texto: str) -> str:
    """Mesma normalização do servidor: sem acento e sem diferença de caixa."""
    decomposto = unicodedata.normalize("NFKD", texto.strip().casefold())
    return "".join(c for c in decomposto if not unicodedata.combining(c))


def _neutralizar_genero(palavra: str) -> str:
    """Remove a vogal final de gênero gramatical ('o'/'a') de uma palavra já
    normalizada, para comparar nomes de cargo sem depender de quem pediu ter
    escrito a forma exata (masculina) que está no diretório.

    Só se aplica a palavras com mais de 2 letras, para não mexer em
    preposições curtas ('de', 'da') que o cargo sempre carrega junto."""
    if len(palavra) > 2 and palavra[-1] in "oa":
        return palavra[:-1]
    return palavra


def _normalizar_cargo(texto: str) -> str:
    """``_normalizar`` seguido de neutralização de gênero palavra a palavra.

    Sem isso, "engenheira de software" (como uma pessoa real é descrita no
    pedido) nunca batia com "Engenheiro de software" (como o cargo está
    cadastrado no diretório) — ambos os dois viram "engenheir de software"
    aqui, então passam a bater nos dois sentidos, para qualquer cargo cuja
    única diferença seja a flexão de gênero."""
    return " ".join(_neutralizar_genero(p) for p in _normalizar(texto).split())


def _resultado_para_dict(resultado: Any) -> dict[str, Any]:
    """Extrai o dict de retorno de uma ferramenta MCP (structuredContent ou texto)."""
    structured = getattr(resultado, "structuredContent", None)
    if structured:
        # FastMCP embrulha o retorno não-objeto em {"result": ...}; nossas
        # ferramentas sempre devolvem dict, então ele chega direto.
        return structured
    for parte in resultado.content:
        texto = getattr(parte, "text", None)
        if texto:
            return json.loads(texto)
    raise ValueError("resposta MCP sem conteúdo utilizável")


class DiretorioMCP:
    """Cliente MCP para o diretório da Nimbus — uma sessão nova por chamada."""

    def __init__(self, url: str = URL_PADRAO) -> None:
        self._url = url

    async def conectar(self) -> None:
        """Mantido só por compatibilidade de API; não há conexão para abrir
        antecipadamente — cada chamada abre e fecha a sua."""

    async def fechar(self) -> None:
        """Mantido só por compatibilidade de API; ver :meth:`conectar`."""

    async def __aenter__(self) -> "DiretorioMCP":
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def _chamar(self, ferramenta: str, **argumentos: Any) -> dict[str, Any]:
        async with streamablehttp_client(self._url) as (leitura, escrita, _):
            async with ClientSession(leitura, escrita) as sessao:
                await sessao.initialize()
                resultado = await sessao.call_tool(ferramenta, argumentos)
        if resultado.isError:
            raise RuntimeError(f"ferramenta MCP {ferramenta!r} falhou: {resultado.content}")
        return _resultado_para_dict(resultado)

    async def listar_times(self) -> list[dict[str, Any]]:
        return (await self._chamar("listar_times"))["times"]

    async def consultar_time(self, nome_ou_id: str) -> dict[str, Any] | None:
        resultado = await self._chamar("consultar_time", nome_ou_id=nome_ou_id)
        return resultado if resultado.get("encontrado") else None

    async def listar_cargos(self) -> tuple[list[dict[str, Any]], list[str]]:
        resultado = await self._chamar("listar_cargos")
        return resultado["cargos"], resultado["niveis"]

    async def consultar_colaborador(self, nome_ou_email: str) -> dict[str, Any] | None:
        resultado = await self._chamar("consultar_colaborador", nome_ou_email=nome_ou_email)
        return resultado if resultado.get("encontrado") else None

    # --- conveniências de validação, usadas pelo nó de validação -----------

    async def validar_time(self, time: str) -> dict[str, Any] | None:
        return await self.consultar_time(time)

    async def validar_nivel(self, nivel: str) -> bool:
        _, niveis = await self.listar_cargos()
        return _normalizar(nivel) in {_normalizar(n) for n in niveis}

    async def canonizar_nivel(self, nivel: str) -> str | None:
        """Devolve a grafia exata do nível no diretório (ex.: 'senior'), ou None."""
        _, niveis = await self.listar_cargos()
        alvo = _normalizar(nivel)
        for n in niveis:
            if _normalizar(n) == alvo:
                return n
        return None

    async def validar_cargo(self, cargo: str) -> dict[str, Any] | None:
        cargos, _ = await self.listar_cargos()
        alvo = _normalizar_cargo(cargo)
        for c in cargos:
            if alvo in (_normalizar_cargo(c["id"]), _normalizar_cargo(c["nome"])):
                return c
        return None
