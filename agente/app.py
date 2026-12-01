"""A API da esteira de acessos — Requisito 8 do enunciado.

Sobe em ``http://localhost:8000`` e segue exatamente o contrato do
enunciado: ``POST /pedidos``, ``POST /pedidos/{id}/respostas``,
``GET /pedidos/{id}`` e ``GET /pedidos/{id}/trilha``.

Esta API não guarda o estado do pedido num banco próprio: ela lê e escreve
só pela sessão do ADK (:class:`SqliteSessionService`, num arquivo em
``var/sessoes.db``). Cada pedido é uma sessão, com o próprio ``pedido_id``
como ``session_id``. É essa sessão em arquivo — não um banco paralelo —
quem garante a Garantia 2 (a pendência sobrevive a um reinício da API) e a
trilha de auditoria persistente: tudo o que o workflow grava em
``ctx.state`` e cada evento de pergunta/resposta ficam no mesmo arquivo,
e um ``GET`` depois de reiniciar o processo lê exatamente o que havia
antes.
"""

from __future__ import annotations

import logging
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

load_dotenv()

from fastapi import Body, FastAPI, HTTPException
from fastapi.responses import JSONResponse
from google.adk.runners import Runner
from google.adk.sessions.session import Session
from google.adk.sessions.sqlite_session_service import SqliteSessionService
from google.adk.workflow.utils._workflow_hitl_utils import create_request_input_response
from google.genai import types
from pydantic import BaseModel

from . import recursos, workflow
from .diretorio_mcp_client import DiretorioMCP
from .sistemas_client import ClienteSistemas

logger = logging.getLogger("agente.app")

APP_NAME = "nimbus-esteira-de-acessos"
USER_ID = "rh"  # a API não tem autenticação (fora de escopo); um único "usuário" lógico.
VAR_DIR = Path(__file__).resolve().parent.parent / "var"
VAR_DIR.mkdir(parents=True, exist_ok=True)

# Nome que agente/workflow.py usa para o function_call de pergunta humana —
# ver google.adk.workflow.utils._workflow_hitl_utils.REQUEST_INPUT_FUNCTION_CALL_NAME.
_NOME_FUNCTION_CALL_PERGUNTA = "adk_request_input"

session_service = SqliteSessionService(db_path=str(VAR_DIR / "sessoes.db"))
runner = Runner(
    app_name=APP_NAME,
    agent=workflow.esteira_de_acessos,
    session_service=session_service,
)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    diretorio = DiretorioMCP()
    await diretorio.conectar()
    sistemas = ClienteSistemas()
    recursos.definir(diretorio, sistemas)
    try:
        yield
    finally:
        await diretorio.fechar()
        await sistemas.fechar()


app = FastAPI(
    title="Esteira de acessos da Nimbus",
    description="Admissão e desligamento de acessos a partir de pedidos em texto livre do RH.",
    lifespan=lifespan,
)


class CorpoPedido(BaseModel):
    texto: str


class CorpoResposta(BaseModel):
    pendencia_id: str
    resposta: dict[str, Any]


# --- leitura do estado persistido (sessão do ADK) --------------------------


def _pendencia_aberta(session: Session) -> dict[str, Any] | None:
    """Acha a pergunta (``adk_request_input``) em aberto mais recente.

    Varre os eventos da sessão em vez de guardar "a pendência atual" num
    campo à parte: a sessão (persistida em arquivo) já é a fonte da
    verdade. Um mesmo ``interrupt_id`` pode se repetir várias vezes — é
    assim que ``validar_e_rotear`` pergunta de novo quando a resposta do
    RH ainda não resolve o campo (ex.: um time que não existe) — então o
    emparelhamento não pode ser "esse id já apareceu numa resposta
    alguma vez": precisa respeitar a ORDEM dos eventos. Cada chamada
    reabre o id; a resposta que vem depois dela fecha. O id ainda aberto
    por último é a pendência atual.
    """
    abertas: dict[str, dict[str, Any]] = {}
    ordem: list[str] = []
    for event in session.events:
        if not event.content or not event.content.parts:
            continue
        for part in event.content.parts:
            fc = part.function_call
            if fc and fc.name == _NOME_FUNCTION_CALL_PERGUNTA and fc.id:
                abertas[fc.id] = fc.args or {}
                if fc.id in ordem:
                    ordem.remove(fc.id)
                ordem.append(fc.id)
            fr = part.function_response
            if fr and fr.id and fr.id in abertas:
                del abertas[fr.id]
                if fr.id in ordem:
                    ordem.remove(fr.id)

    if not ordem:
        return None

    id_pendencia = ordem[-1]
    args = abertas[id_pendencia]
    tipo = "dado_faltante" if id_pendencia.startswith("dado_faltante:") else "aprovacao"
    pendencia: dict[str, Any] = {
        "id": id_pendencia,
        "tipo": tipo,
        "mensagem": args.get("message"),
    }
    if tipo == "aprovacao":
        payload = args.get("payload") or {}
        pendencia["gestor"] = payload.get("gestor")
        pendencia["acessos_sensiveis"] = payload.get("acessos_sensiveis")
    return pendencia


def _construir_resposta(pedido_id: str, session: Session) -> dict[str, Any]:
    estado = session.state
    pendencia = _pendencia_aberta(session)
    if pendencia is not None:
        situacao = "aguardando_resposta"
    else:
        situacao = estado.get("situacao", "aguardando_resposta")
    return {
        "pedido_id": pedido_id,
        "situacao": situacao,
        "pendencia": pendencia,
        "pedido": estado.get("pedido"),
        "acessos": estado.get("acessos", {"criados": [], "revogados": []}),
    }


async def _obter_sessao_ou_404(pedido_id: str) -> Session:
    session = await session_service.get_session(
        app_name=APP_NAME, user_id=USER_ID, session_id=pedido_id
    )
    if session is None:
        raise HTTPException(status_code=404, detail="pedido não encontrado")
    return session


async def _executar(pedido_id: str, mensagem: types.Content) -> None:
    """Dirige o Runner até o workflow concluir ou parar numa pendência.

    O próprio laço é o "cliente" que o enunciado menciona nas dicas finais:
    fora do ``adk web``, é assim que se entrega uma nova mensagem (ou uma
    resposta a uma pausa pendente) e se espera o resultado — consumindo o
    gerador de eventos do ``Runner`` até o fim.
    """
    try:
        async for _event in runner.run_async(
            user_id=USER_ID, session_id=pedido_id, new_message=mensagem
        ):
            pass
    except Exception:
        logger.exception("falha ao processar o pedido %s", pedido_id)


# --- rotas ------------------------------------------------------------------


@app.post("/pedidos", status_code=201)
async def abrir_pedido(corpo: CorpoPedido = Body(...)) -> JSONResponse:
    pedido_id = str(uuid.uuid4())
    await session_service.create_session(
        app_name=APP_NAME,
        user_id=USER_ID,
        session_id=pedido_id,
        state={"pedido_id": pedido_id},
    )
    mensagem = types.Content(role="user", parts=[types.Part(text=corpo.texto)])
    await _executar(pedido_id, mensagem)
    session = await _obter_sessao_ou_404(pedido_id)
    return JSONResponse(status_code=201, content=_construir_resposta(pedido_id, session))


@app.post("/pedidos/{pedido_id}/respostas")
async def responder_pendencia(pedido_id: str, corpo: CorpoResposta = Body(...)) -> JSONResponse:
    session = await _obter_sessao_ou_404(pedido_id)
    pendencia = _pendencia_aberta(session)
    if pendencia is None or pendencia["id"] != corpo.pendencia_id:
        return JSONResponse(
            status_code=409,
            content={"erro": "não existe pendência com esse id nesse pedido"},
        )

    parte = create_request_input_response(corpo.pendencia_id, corpo.resposta)
    mensagem = types.Content(role="user", parts=[parte])
    await _executar(pedido_id, mensagem)

    session = await _obter_sessao_ou_404(pedido_id)
    return JSONResponse(status_code=200, content=_construir_resposta(pedido_id, session))


@app.get("/pedidos/{pedido_id}")
async def consultar_pedido(pedido_id: str) -> JSONResponse:
    session = await _obter_sessao_ou_404(pedido_id)
    return JSONResponse(status_code=200, content=_construir_resposta(pedido_id, session))


@app.get("/pedidos/{pedido_id}/trilha")
async def consultar_trilha(pedido_id: str) -> JSONResponse:
    session = await _obter_sessao_ou_404(pedido_id)
    return JSONResponse(status_code=200, content=session.state.get("trilha", []))
