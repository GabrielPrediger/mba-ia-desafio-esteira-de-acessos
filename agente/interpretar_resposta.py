"""Interpreta a resposta em texto livre do RH a uma pendência de dado faltante.

Feito em código, sem chamar o modelo de novo: o enunciado avisa que o fluxo
do avaliador já soma "algumas dezenas" de chamadas ao modelo e que o plano
gratuito tem cota diária curta, então cada rodada de pergunta-resposta do
RH que puder evitar uma chamada extra ao modelo vale a pena. As respostas
do RH nesse ponto do fluxo são curtas e previsíveis ("É do time de Dados",
"É do time Jurídico"), e a comparação final contra o diretório já é
tolerante a acento e caixa (feita via MCP), então uma limpeza de frase
simples é suficiente — e, se não casar com nenhum padrão conhecido, o texto
original é usado do mesmo jeito.
"""

from __future__ import annotations

import re

_PREFIXOS = [
    r"^é\s+(?:do|da|de)\s+time\s+(?:de\s+)?",
    r"^(?:do|da|de)\s+time\s+(?:de\s+)?",
    r"^o\s+time\s+(?:é|eh|e)\s+",
    r"^é\s+(?:do|da|de)\s+n[íi]vel\s+(?:de\s+)?",
    r"^(?:o\s+)?n[íi]vel\s+(?:é|eh|e)\s+",
    r"^é\s+(?:do|da|de)\s+cargo\s+(?:de\s+)?",
    r"^(?:o\s+)?cargo\s+(?:é|eh|e)\s+",
    r"^é\s+(?:do|da|de)\s+",
    r"^time\s*:?\s+",
    r"^n[íi]vel\s*:?\s+",
    r"^cargo\s*:?\s+",
]


def extrair_valor(texto: str) -> str:
    """Remove o "enfeite" comum de uma resposta curta e devolve só o valor."""
    valor = texto.strip()
    for padrao in _PREFIXOS:
        m = re.match(padrao, valor, flags=re.IGNORECASE)
        if m:
            valor = valor[m.end() :].strip()
            break
    return valor.rstrip(".").strip() or texto.strip()
