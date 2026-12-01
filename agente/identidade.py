"""Regra de identidade da Nimbus: como o e-mail de uma pessoa é formado.

Isolado num módulo próprio porque é uma regra de negócio pura (Regra 3 do
enunciado), sem nenhuma dependência de rede ou de modelo: dado um nome
completo, o e-mail é sempre o mesmo. Fica fácil de testar e de reutilizar
tanto na extração do pedido quanto na conferência final.
"""

from __future__ import annotations

import unicodedata


def _sem_acentos(texto: str) -> str:
    """Remove acentos preservando as demais letras (NFKD + filtro de marcas)."""
    normalizado = unicodedata.normalize("NFKD", texto)
    return "".join(c for c in normalizado if not unicodedata.combining(c))


def montar_email(nome_completo: str) -> str:
    """Primeiro nome + último sobrenome, minúsculos, sem acento, com ponto.

    "Beatriz Nunes" -> "beatriz.nunes@nimbus.dev"
    "Otávio Lins"   -> "otavio.lins@nimbus.dev"
    """
    partes = [p for p in nome_completo.strip().split() if p]
    if not partes:
        raise ValueError("Nome completo vazio.")
    primeiro = partes[0]
    ultimo = partes[-1]
    email_local = f"{_sem_acentos(primeiro)}.{_sem_acentos(ultimo)}".lower()
    return f"{email_local}@nimbus.dev"
