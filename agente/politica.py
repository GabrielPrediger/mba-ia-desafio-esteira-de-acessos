"""Garantia 1 — quem decide o acesso é a política, não o modelo.

Este módulo lê ``dados/politica.json`` e aplica a política em código puro:
soma os blocos ``todos`` + ``por_time[time]`` + ``por_nivel[nivel]`` e separa
o que é sensível do que não é, a partir do bloco ``sensiveis``. Nenhuma
chamada de modelo entra nessas funções — elas recebem ``time``/``nivel`` já
validados contra o diretório e devolvem sempre o mesmo resultado para a
mesma entrada. É essa determinação (mesma entrada -> mesma saída, sem
LLM no caminho) que faz dela a "Garantia 1" do enunciado.

Não importa nada do pacote ``nimbus`` — a lógica de ``nimbus/estado.py`` é
só a referência usada para a correção, e foi reimplementada aqui a partir
da regra descrita em ``dados/politica.json``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import json

RAIZ_DO_PROJETO = Path(__file__).resolve().parent.parent
CAMINHO_POLITICA_PADRAO = RAIZ_DO_PROJETO / "dados" / "politica.json"


@dataclass(frozen=True)
class Acessos:
    """Um conjunto de acessos nos quatro sistemas, já sem repetição."""

    email: bool = False
    times_github: tuple[str, ...] = field(default_factory=tuple)
    canais: tuple[str, ...] = field(default_factory=tuple)
    papeis_nuvem: tuple[str, ...] = field(default_factory=tuple)

    def vazio(self) -> bool:
        return (
            not self.email
            and not self.times_github
            and not self.canais
            and not self.papeis_nuvem
        )


def carregar_politica(caminho: Path = CAMINHO_POLITICA_PADRAO) -> dict:
    with open(caminho, encoding="utf-8") as f:
        return json.load(f)


def _sem_repetir(itens: list[str]) -> list[str]:
    """Remove repetições preservando a ordem de primeira aparição."""
    return list(dict.fromkeys(itens))


def calcular_acessos_totais(politica: dict, time: str, nivel: str) -> Acessos:
    """Soma ``todos`` + ``por_time[time]`` + ``por_nivel[nivel]``.

    Devolve o conjunto completo (sensíveis inclusos) — quem decide o que é
    sensível é :func:`separar_sensiveis`, não esta função.
    """
    blocos = [
        politica.get("todos", {}),
        politica.get("por_time", {}).get(time, {}),
        politica.get("por_nivel", {}).get(nivel, {}),
    ]

    email = any(bool(b.get("email")) for b in blocos)
    times_github = _sem_repetir([g for b in blocos for g in b.get("times_github", [])])
    canais = _sem_repetir([c for b in blocos for c in b.get("canais", [])])
    papeis_nuvem = _sem_repetir([p for b in blocos for p in b.get("papeis_nuvem", [])])

    return Acessos(
        email=email,
        times_github=tuple(times_github),
        canais=tuple(canais),
        papeis_nuvem=tuple(papeis_nuvem),
    )


def separar_sensiveis(politica: dict, acessos: Acessos) -> tuple[Acessos, Acessos]:
    """Separa ``acessos`` em (não sensíveis, sensíveis), por ``politica['sensiveis']``.

    Só ``times_github`` e ``papeis_nuvem`` podem ser marcados sensíveis no
    enunciado; e-mail e canais nunca são.
    """
    sensiveis = politica.get("sensiveis", {})
    github_sensiveis = set(sensiveis.get("times_github", []))
    nuvem_sensiveis = set(sensiveis.get("papeis_nuvem", []))

    github_normal = tuple(g for g in acessos.times_github if g not in github_sensiveis)
    github_sens = tuple(g for g in acessos.times_github if g in github_sensiveis)
    nuvem_normal = tuple(p for p in acessos.papeis_nuvem if p not in nuvem_sensiveis)
    nuvem_sens = tuple(p for p in acessos.papeis_nuvem if p in nuvem_sensiveis)

    normais = Acessos(
        email=acessos.email,
        times_github=github_normal,
        canais=acessos.canais,
        papeis_nuvem=nuvem_normal,
    )
    sens = Acessos(
        email=False,
        times_github=github_sens,
        canais=(),
        papeis_nuvem=nuvem_sens,
    )
    return normais, sens


def acessos_para_admissao(
    politica: dict, time: str, nivel: str
) -> tuple[Acessos, Acessos]:
    """Atalho: calcula o total e já devolve (não sensíveis, sensíveis)."""
    totais = calcular_acessos_totais(politica, time, nivel)
    return separar_sensiveis(politica, totais)
