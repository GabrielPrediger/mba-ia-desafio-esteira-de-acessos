"""Acesso compartilhado aos clientes de infraestrutura (MCP e sistemas simulados).

Os nós do workflow só recebem ``ctx`` como parâmetro — não há como passar o
cliente MCP ou o cliente HTTP dos sistemas por argumento. Eles moram aqui,
num módulo compartilhado, criados uma vez na subida da API
(``agente/app.py``, no ``lifespan``) e reaproveitados por todo pedido.

De propósito, eles não entram no estado da sessão: não são serializáveis
(são conexões vivas) e não são dado do pedido — são infraestrutura, igual a
uma conexão de banco que uma aplicação comum manteria fora do que persiste.
"""

from __future__ import annotations

from .diretorio_mcp_client import DiretorioMCP
from .sistemas_client import ClienteSistemas

_diretorio: DiretorioMCP | None = None
_sistemas: ClienteSistemas | None = None


def definir(diretorio: DiretorioMCP, sistemas: ClienteSistemas) -> None:
    global _diretorio, _sistemas
    _diretorio = diretorio
    _sistemas = sistemas


def diretorio() -> DiretorioMCP:
    if _diretorio is None:
        raise RuntimeError("recursos não inicializados — chame recursos.definir() na subida da API.")
    return _diretorio


def sistemas() -> ClienteSistemas:
    if _sistemas is None:
        raise RuntimeError("recursos não inicializados — chame recursos.definir() na subida da API.")
    return _sistemas
