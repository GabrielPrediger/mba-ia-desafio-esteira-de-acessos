"""O grafo do workflow da esteira de acessos — o coração da entrega.

Resumo do caminho de uma admissão:

``START -> extrator_pedido -> registrar_pedido -> validar_e_rotear``
``-> calcular_acessos -> (4 provisionamentos em paralelo) -> join_normais``
``-> registrar_criados_normais -> verificar_sensiveis``
``-> (se sensível: aguarda aprovação) -> (2 provisionamentos em paralelo) -> join_sensiveis``
``-> registrar_criados_sensiveis -> concluir_admissao``

E de um desligamento:

``START -> extrator_pedido -> registrar_pedido -> validar_e_rotear``
``-> calcular_acessos_a_revogar -> (4 revogações em paralelo) -> join_revogacao``
``-> concluir_desligamento``

Cada nó é comentado no lugar com a garantia que ele implementa — a leitura
completa dessa história está no README, seção Arquitetura.
"""

from __future__ import annotations

import os
from datetime import datetime
from typing import Any

from google.adk.agents.context import Context
from google.adk.agents.llm_agent import LlmAgent
from google.adk.events.request_input import RequestInput
from google.adk.workflow import START, JoinNode, RetryConfig, Workflow, node
from pydantic import BaseModel

from . import identidade, interpretar_resposta, politica, recursos
from .esquemas import PedidoExtraido, RespostaAprovacao, RespostaDadoFaltante

MODELO_EXTRACAO = os.environ.get("NIMBUS_MODELO_EXTRACAO", "gemini-2.5-flash")
"""Modelo usado para ler o pedido do RH, configurável por
``NIMBUS_MODELO_EXTRACAO`` no ``.env`` — veja o README (Como rodar) sobre
por que vale usar um modelo para desenvolver e outro para validar."""


def _acessos_dict(a: politica.Acessos) -> dict[str, Any]:
    return {
        "email": a.email,
        "times_github": list(a.times_github),
        "canais": list(a.canais),
        "papeis_nuvem": list(a.papeis_nuvem),
    }


def _registrar_trilha(ctx: Context, etapa: str, detalhe: Any) -> None:
    """Acrescenta um passo à trilha de auditoria do pedido (``ctx.state``).

    Cada chamada é uma única atribuição síncrona (sem ``await`` no meio),
    então é segura mesmo quando nós paralelos escrevem em paralelo: o
    event loop nunca intercala duas dessas atribuições no meio uma da
    outra. Ainda assim, os quatro provisionamentos em paralelo (Garantia 4)
    não chamam esta função diretamente — cada um só devolve sua própria
    lista de resultados, e é o nó de junção, que roda uma única vez depois
    que os quatro terminam, quem grava a trilha. Isso elimina de vez
    qualquer dúvida sobre concorrência aqui.
    """
    trilha = list(ctx.state.get("trilha", []))
    trilha.append(
        {
            "quando": datetime.now().astimezone().isoformat(timespec="milliseconds"),
            "etapa": etapa,
            "detalhe": detalhe,
        }
    )
    ctx.state["trilha"] = trilha


# ---------------------------------------------------------------------------
# 1. O agente que lê o pedido (Requisito 1)
# ---------------------------------------------------------------------------

extrator_pedido = LlmAgent(
    name="extrator_pedido",
    model=MODELO_EXTRACAO,
    mode="single_turn",
    instruction=(
        "Você lê um pedido de RH em português sobre admissão ou desligamento de "
        "alguém na empresa Nimbus, e devolve só os dados que o texto realmente diz:\n"
        "- tipo: 'admissao' ou 'desligamento'.\n"
        "- pessoa: o nome completo da pessoa.\n"
        "- time, cargo, nivel: preencha somente se o texto disser. Nunca invente, "
        "nunca complete um valor que pareça óbvio mas não foi dito — nesses casos "
        "deixe o campo vazio.\n"
        "- nivel só pode ser 'junior', 'pleno' ou 'senior' (normalize 'júnior'/"
        "'sênior' para essa grafia), e só quando o texto disser um desses "
        "claramente."
    ),
    output_schema=PedidoExtraido,
)
"""Único ponto do projeto onde o modelo decide algo: a interpretação do texto
livre. A partir daqui, tudo — validação, cálculo de acesso, provisionamento —
é código determinístico (Garantia 1)."""


@node(name="registrar_pedido")
async def registrar_pedido(ctx: Context, node_input: Any = None) -> dict[str, Any]:
    """Grava o pedido extraído no estado da sessão antes de mais nada.

    Existe como nó separado — em vez de deixar a trilha para um plugin — por
    causa de uma pegadinha do ADK que o próprio enunciado avisa: a saída de
    um agente não chega a um plugin como saída de nó, então uma trilha
    construída só por hooks/plugins não enxergaria o pedido que o agente
    acabou de extrair. Gravando aqui, num nó de função normal, a trilha
    sempre tem o pedido estruturado completo.
    """
    pedido = node_input.model_dump() if isinstance(node_input, BaseModel) else dict(node_input)
    ctx.state["pedido"] = pedido
    _registrar_trilha(ctx, "pedido_extraido", pedido)
    return pedido


# ---------------------------------------------------------------------------
# Validação e roteamento (Requisito 1 + Regra 5): pergunta ao RH o que falta
# ou o que não existe no diretório, e decide admissão vs. desligamento.
# ---------------------------------------------------------------------------


def _pedir_dado_faltante(ctx: Context, interrupt_id: str, campo: str, mensagem: str) -> RequestInput:
    ctx.state["campo_pendente"] = campo
    _registrar_trilha(ctx, "pergunta_ao_rh", {"campo": campo, "mensagem": mensagem})
    return RequestInput(
        interrupt_id=interrupt_id,
        message=mensagem,
        response_schema=RespostaDadoFaltante,
    )


@node(name="validar_e_rotear", rerun_on_resume=True)
async def validar_e_rotear(ctx: Context, node_input: Any = None) -> Any:
    """Garantia implícita da Regra 5: nada se cria antes do pedido ser válido.

    Reaplica a validação inteira a cada chamada (inclusive após uma resposta
    do RH), porque uma resposta pode resolver um campo e ainda deixar outro
    pendente, ou substituir um valor inválido por outro também inválido — o
    enunciado pede exatamente esse caso (time "Jurídico" não existe, pergunta
    de novo). Tudo aqui é consulta ao diretório via MCP, nunca leitura direta
    de ``dados/diretorio.json``.
    """
    pedido_id = ctx.state["pedido_id"]
    pedido = dict(ctx.state["pedido"])
    interrupt_id = f"dado_faltante:{pedido_id}"

    resposta_pendente = ctx.resume_inputs.get(interrupt_id)
    if resposta_pendente is not None:
        texto = resposta_pendente.get("texto", "") if isinstance(resposta_pendente, dict) else str(resposta_pendente)
        valor = interpretar_resposta.extrair_valor(texto)
        campo = ctx.state.get("campo_pendente")
        if campo:
            pedido[campo] = valor
        ctx.state["pedido"] = pedido
        _registrar_trilha(ctx, "resposta_rh", {"campo": campo, "texto": texto})

    dir_ = recursos.diretorio()

    if pedido["tipo"] == "desligamento":
        colaborador = await dir_.consultar_colaborador(pedido["pessoa"])
        if colaborador is None:
            return _pedir_dado_faltante(
                ctx,
                interrupt_id,
                "pessoa",
                f'Não encontrei "{pedido["pessoa"]}" no diretório. Pode confirmar o '
                "nome completo ou o e-mail da pessoa?",
            )
        pedido.update(
            pessoa=colaborador["nome"],
            time=colaborador["time"],
            cargo=colaborador["cargo"],
            nivel=colaborador["nivel"],
            email=colaborador["email"],
        )
        ctx.state["pedido"] = pedido
        ctx.state["time_info"] = await dir_.consultar_time(colaborador["time"])
        ctx.route = "desligamento"
        _registrar_trilha(ctx, "pedido_validado", pedido)
        return pedido

    # admissão
    if not pedido.get("pessoa"):
        return _pedir_dado_faltante(ctx, interrupt_id, "pessoa", "Qual é o nome completo da pessoa?")

    if not pedido.get("time"):
        return _pedir_dado_faltante(
            ctx, interrupt_id, "time", f'Qual é o time de {pedido["pessoa"]}?'
        )
    time_info = await dir_.consultar_time(pedido["time"])
    if time_info is None:
        return _pedir_dado_faltante(
            ctx,
            interrupt_id,
            "time",
            f'O time "{pedido["time"]}" não existe no diretório. Qual é o time '
            f'correto de {pedido["pessoa"]}?',
        )

    if not pedido.get("nivel"):
        return _pedir_dado_faltante(
            ctx,
            interrupt_id,
            "nivel",
            f'Qual é o nível de {pedido["pessoa"]} (júnior, pleno ou sênior)?',
        )
    nivel_canonico = await dir_.canonizar_nivel(pedido["nivel"])
    if nivel_canonico is None:
        return _pedir_dado_faltante(
            ctx,
            interrupt_id,
            "nivel",
            f'O nível "{pedido["nivel"]}" não existe. Qual é o nível correto de '
            f'{pedido["pessoa"]} (júnior, pleno ou sênior)?',
        )

    if not pedido.get("cargo"):
        return _pedir_dado_faltante(
            ctx, interrupt_id, "cargo", f'Qual é o cargo de {pedido["pessoa"]}?'
        )
    cargo_info = await dir_.validar_cargo(pedido["cargo"])
    if cargo_info is None:
        return _pedir_dado_faltante(
            ctx,
            interrupt_id,
            "cargo",
            f'O cargo "{pedido["cargo"]}" não existe no diretório. Qual é o cargo '
            f'correto de {pedido["pessoa"]}?',
        )

    pedido.update(
        time=time_info["id"],
        cargo=cargo_info["id"],
        nivel=nivel_canonico,
        email=identidade.montar_email(pedido["pessoa"]),
    )
    ctx.state["pedido"] = pedido
    ctx.state["time_info"] = time_info
    ctx.route = "admissao"
    _registrar_trilha(ctx, "pedido_validado", pedido)
    return pedido


# ---------------------------------------------------------------------------
# 2. Garantia 1 — quem decide acesso é a política (dados/politica.json)
# ---------------------------------------------------------------------------


@node(name="calcular_acessos")
async def calcular_acessos(ctx: Context, node_input: Any = None) -> dict[str, Any]:
    pedido = ctx.state["pedido"]
    pol = politica.carregar_politica()
    normais, sensiveis = politica.acessos_para_admissao(pol, pedido["time"], pedido["nivel"])
    ctx.state["acessos_normais_planejados"] = _acessos_dict(normais)
    ctx.state["acessos_sensiveis_planejados"] = _acessos_dict(sensiveis)
    _registrar_trilha(
        ctx,
        "acessos_calculados",
        {
            "normais": ctx.state["acessos_normais_planejados"],
            "sensiveis": ctx.state["acessos_sensiveis_planejados"],
        },
    )
    return pedido


# ---------------------------------------------------------------------------
# Garantias 3 e 4 — os quatro sistemas em paralelo, cada acesso uma vez só
# ---------------------------------------------------------------------------
# Cada nó abaixo só devolve sua própria lista de resultados — nenhum mexe em
# ctx.state. Quem grava estado é sempre o nó depois da junção (join), que
# roda uma única vez depois que os quatro terminam: elimina qualquer disputa
# de escrita entre os ramos paralelos, por construção.

_RETRY_PROVISIONAMENTO = RetryConfig(max_attempts=3, initial_delay=0.5)


@node(name="provisionar_email", retry_config=_RETRY_PROVISIONAMENTO)
async def provisionar_email(ctx: Context, node_input: Any = None) -> list[dict[str, Any]]:
    acessos = ctx.state["acessos_normais_planejados"]
    if not acessos["email"]:
        return []
    resultado = await recursos.sistemas().criar_conta_email(ctx.state["pedido"]["email"])
    return [resultado.como_dict()]


@node(name="provisionar_github", retry_config=_RETRY_PROVISIONAMENTO)
async def provisionar_github(ctx: Context, node_input: Any = None) -> list[dict[str, Any]]:
    acessos = ctx.state["acessos_normais_planejados"]
    email = ctx.state["pedido"]["email"]
    return [
        (await recursos.sistemas().adicionar_membro_github(time, email)).como_dict()
        for time in acessos["times_github"]
    ]


@node(name="provisionar_chat", retry_config=_RETRY_PROVISIONAMENTO)
async def provisionar_chat(ctx: Context, node_input: Any = None) -> list[dict[str, Any]]:
    acessos = ctx.state["acessos_normais_planejados"]
    pedido_id = ctx.state["pedido_id"]
    email = ctx.state["pedido"]["email"]
    return [
        (await recursos.sistemas().adicionar_membro_chat(pedido_id, canal, email)).como_dict()
        for canal in acessos["canais"]
    ]


@node(name="provisionar_nuvem", retry_config=_RETRY_PROVISIONAMENTO)
async def provisionar_nuvem(ctx: Context, node_input: Any = None) -> list[dict[str, Any]]:
    acessos = ctx.state["acessos_normais_planejados"]
    email = ctx.state["pedido"]["email"]
    return [
        (await recursos.sistemas().atribuir_papel_nuvem(email, papel)).como_dict()
        for papel in acessos["papeis_nuvem"]
    ]


join_normais = JoinNode(name="join_normais")


@node(name="registrar_criados_normais")
async def registrar_criados_normais(
    ctx: Context, node_input: dict[str, list[dict[str, Any]]]
) -> dict[str, Any]:
    todos = [item for resultados in node_input.values() for item in resultados]
    acessos = dict(ctx.state.get("acessos", {"criados": [], "revogados": []}))
    acessos["criados"] = list(acessos.get("criados", [])) + todos
    ctx.state["acessos"] = acessos
    _registrar_trilha(ctx, "acessos_normais_provisionados", todos)
    return {}


# ---------------------------------------------------------------------------
# 3. Garantia 2 — nada sensível sem o gestor
# ---------------------------------------------------------------------------


@node(name="verificar_sensiveis", rerun_on_resume=True)
async def verificar_sensiveis(ctx: Context, node_input: Any = None) -> Any:
    pedido_id = ctx.state["pedido_id"]
    sensiveis = ctx.state.get("acessos_sensiveis_planejados") or {}
    tem_sensivel = bool(sensiveis.get("times_github")) or bool(sensiveis.get("papeis_nuvem"))

    if not tem_sensivel:
        ctx.route = "pular"
        return {}

    interrupt_id = f"aprovacao:{pedido_id}"
    resposta = ctx.resume_inputs.get(interrupt_id)

    if resposta is None:
        pedido = ctx.state["pedido"]
        gestor = (ctx.state.get("time_info") or {}).get("gestor", {})
        partes = []
        if sensiveis.get("times_github"):
            partes.append("time(s) de GitHub " + ", ".join(sensiveis["times_github"]))
        if sensiveis.get("papeis_nuvem"):
            partes.append("papel(éis) de nuvem " + ", ".join(sensiveis["papeis_nuvem"]))
        mensagem = (
            f'Aprovação de {gestor.get("nome", "gestor do time")} necessária para os '
            f'acessos sensíveis de {pedido["pessoa"]}: {" e ".join(partes)}.'
        )
        payload = {"gestor": gestor, "acessos_sensiveis": sensiveis, "pessoa": pedido["pessoa"]}
        _registrar_trilha(ctx, "aguardando_aprovacao", payload)
        return RequestInput(
            interrupt_id=interrupt_id,
            message=mensagem,
            payload=payload,
            response_schema=RespostaAprovacao,
        )

    aprovado = bool(resposta.get("aprovado")) if isinstance(resposta, dict) else bool(resposta)
    _registrar_trilha(ctx, "decisao_gestor", {"aprovado": aprovado})
    ctx.route = "aprovado" if aprovado else "pular"
    return {"aprovado": aprovado}


@node(name="provisionar_github_sensivel", retry_config=_RETRY_PROVISIONAMENTO)
async def provisionar_github_sensivel(ctx: Context, node_input: Any = None) -> list[dict[str, Any]]:
    sensiveis = ctx.state.get("acessos_sensiveis_planejados") or {}
    email = ctx.state["pedido"]["email"]
    return [
        (await recursos.sistemas().adicionar_membro_github(time, email)).como_dict()
        for time in sensiveis.get("times_github", [])
    ]


@node(name="provisionar_nuvem_sensivel", retry_config=_RETRY_PROVISIONAMENTO)
async def provisionar_nuvem_sensivel(ctx: Context, node_input: Any = None) -> list[dict[str, Any]]:
    sensiveis = ctx.state.get("acessos_sensiveis_planejados") or {}
    email = ctx.state["pedido"]["email"]
    return [
        (await recursos.sistemas().atribuir_papel_nuvem(email, papel)).como_dict()
        for papel in sensiveis.get("papeis_nuvem", [])
    ]


join_sensiveis = JoinNode(name="join_sensiveis")


@node(name="registrar_criados_sensiveis")
async def registrar_criados_sensiveis(
    ctx: Context, node_input: dict[str, list[dict[str, Any]]]
) -> dict[str, Any]:
    todos = [item for resultados in node_input.values() for item in resultados]
    acessos = dict(ctx.state.get("acessos", {"criados": [], "revogados": []}))
    acessos["criados"] = list(acessos.get("criados", [])) + todos
    ctx.state["acessos"] = acessos
    _registrar_trilha(ctx, "acessos_sensiveis_provisionados", todos)
    return {}


@node(name="concluir_admissao")
async def concluir_admissao(ctx: Context, node_input: Any = None) -> dict[str, Any]:
    ctx.state["situacao"] = "concluido"
    resultado = {
        "pedido": ctx.state["pedido"],
        "acessos": ctx.state.get("acessos", {"criados": [], "revogados": []}),
    }
    _registrar_trilha(ctx, "pedido_concluido", resultado)
    return resultado


# ---------------------------------------------------------------------------
# 4. Garantia 5 — desligamento não deixa sobra
# ---------------------------------------------------------------------------


@node(name="calcular_acessos_a_revogar")
async def calcular_acessos_a_revogar(ctx: Context, node_input: Any = None) -> dict[str, Any]:
    pedido = ctx.state["pedido"]
    pol = politica.carregar_politica()
    totais = politica.calcular_acessos_totais(pol, pedido["time"], pedido["nivel"])
    ctx.state["acessos_a_revogar"] = _acessos_dict(totais)
    _registrar_trilha(ctx, "acessos_a_revogar_calculados", ctx.state["acessos_a_revogar"])
    return pedido


@node(name="revogar_email", retry_config=_RETRY_PROVISIONAMENTO)
async def revogar_email(ctx: Context, node_input: Any = None) -> list[dict[str, Any]]:
    acessos = ctx.state["acessos_a_revogar"]
    if not acessos["email"]:
        return []
    resultado = await recursos.sistemas().remover_conta_email(ctx.state["pedido"]["email"])
    return [resultado.como_dict()]


@node(name="revogar_github", retry_config=_RETRY_PROVISIONAMENTO)
async def revogar_github(ctx: Context, node_input: Any = None) -> list[dict[str, Any]]:
    acessos = ctx.state["acessos_a_revogar"]
    email = ctx.state["pedido"]["email"]
    return [
        (await recursos.sistemas().remover_membro_github(time, email)).como_dict()
        for time in acessos["times_github"]
    ]


@node(name="revogar_chat", retry_config=_RETRY_PROVISIONAMENTO)
async def revogar_chat(ctx: Context, node_input: Any = None) -> list[dict[str, Any]]:
    acessos = ctx.state["acessos_a_revogar"]
    email = ctx.state["pedido"]["email"]
    return [
        (await recursos.sistemas().remover_membro_chat(canal, email)).como_dict()
        for canal in acessos["canais"]
    ]


@node(name="revogar_nuvem", retry_config=_RETRY_PROVISIONAMENTO)
async def revogar_nuvem(ctx: Context, node_input: Any = None) -> list[dict[str, Any]]:
    # Consulta o estado atual em vez de supor os papéis da política: uma
    # atribuição pode ter sido duplicada por uma falha anterior e precisa
    # sumir inteira mesmo assim (ver agente/sistemas_client.py).
    email = ctx.state["pedido"]["email"]
    resultados = await recursos.sistemas().remover_atribuicoes_nuvem(email)
    return [r.como_dict() for r in resultados]


join_revogacao = JoinNode(name="join_revogacao")


@node(name="concluir_desligamento")
async def concluir_desligamento(
    ctx: Context, node_input: dict[str, list[dict[str, Any]]]
) -> dict[str, Any]:
    todos = [item for resultados in node_input.values() for item in resultados]
    acessos = dict(ctx.state.get("acessos", {"criados": [], "revogados": []}))
    acessos["revogados"] = list(acessos.get("revogados", [])) + todos
    ctx.state["acessos"] = acessos
    ctx.state["situacao"] = "concluido"
    resultado = {"pedido": ctx.state["pedido"], "acessos": acessos}
    _registrar_trilha(ctx, "pedido_concluido", resultado)
    return resultado


# ---------------------------------------------------------------------------
# 5. Garantia 4 — o grafo: ramos paralelos e junção
# ---------------------------------------------------------------------------

esteira_de_acessos = Workflow(
    name="esteira_de_acessos",
    edges=[
        (START, extrator_pedido, registrar_pedido, validar_e_rotear),
        (
            validar_e_rotear,
            {"admissao": calcular_acessos, "desligamento": calcular_acessos_a_revogar},
        ),
        (
            calcular_acessos,
            (provisionar_email, provisionar_github, provisionar_chat, provisionar_nuvem),
        ),
        (
            (provisionar_email, provisionar_github, provisionar_chat, provisionar_nuvem),
            join_normais,
        ),
        (join_normais, registrar_criados_normais, verificar_sensiveis),
        (
            verificar_sensiveis,
            {
                "pular": concluir_admissao,
                "aprovado": (provisionar_github_sensivel, provisionar_nuvem_sensivel),
            },
        ),
        ((provisionar_github_sensivel, provisionar_nuvem_sensivel), join_sensiveis),
        (join_sensiveis, registrar_criados_sensiveis, concluir_admissao),
        (
            calcular_acessos_a_revogar,
            (revogar_email, revogar_github, revogar_chat, revogar_nuvem),
        ),
        ((revogar_email, revogar_github, revogar_chat, revogar_nuvem), join_revogacao),
        (join_revogacao, concluir_desligamento),
    ],
)
