"""Esquemas (Pydantic) trocados entre o agente, o workflow e a API."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class PedidoExtraido(BaseModel):
    """O que o agente extrai do texto livre do RH — nada além disso.

    Quem decide se ``time``/``cargo``/``nivel`` existem de verdade é o nó de
    validação, consultando o diretório pelo MCP; o agente só interpreta o
    texto, sem inventar valor para o que não foi dito.
    """

    tipo: Literal["admissao", "desligamento"] = Field(
        description="'admissao' ou 'desligamento', conforme o texto do RH."
    )
    pessoa: str = Field(description="Nome completo da pessoa, como aparece no texto.")
    time: str | None = Field(
        default=None, description="Nome do time mencionado, se houver. Não inventar."
    )
    cargo: str | None = Field(
        default=None, description="Nome do cargo mencionado, se houver. Não inventar."
    )
    nivel: str | None = Field(
        default=None,
        description="Nível mencionado (junior, pleno ou senior), se houver. Não inventar.",
    )


class RespostaDadoFaltante(BaseModel):
    """Corpo de ``resposta`` esperado numa pendência do tipo ``dado_faltante``."""

    texto: str


class RespostaAprovacao(BaseModel):
    """Corpo de ``resposta`` esperado numa pendência do tipo ``aprovacao``."""

    aprovado: bool
