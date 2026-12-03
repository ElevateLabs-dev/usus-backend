import json
import time
import uuid as uuid_lib
from typing import Annotated
from uuid import UUID

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    Header,
    HTTPException,
    Query,
    Request,
    status,
)
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import settings
from src.core.database import AsyncSessionLocal, get_db
from src.core.dependencies import AuthContext, UserRole, get_auth_context
from src.domains.billing import service as billing
from src.domains.evaluations.crud import (
    evaluation_result as eval_result_repo,
)
from src.domains.evaluations.runner import run_evaluation
from src.domains.evaluations.schemas import (
    EvaluationResultDetailResponse,
)
from src.domains.scenarios.crud import scenario as scenario_repo
from src.domains.scenarios.service import ScenarioService
from src.domains.simulations import history
from src.domains.simulations.crud import (
    message as message_repo,
)
from src.domains.simulations.crud import (
    session as session_repo,
)
from src.domains.simulations.customer import customer_reply, stream_customer_reply
from src.domains.simulations.models import MessageRole, Session, SessionStatus
from src.domains.simulations.schemas import (
    HistoryPage,
    SendMessageRequest,
    SendMessageResponse,
    SessionDetail,
    SessionResponse,
    StartSessionRequest,
    VoiceEndRequest,
    VoiceStartResponse,
)
from src.domains.simulations.service import SimulationService
from src.domains.simulations.voice import (
    VOICE_INSTRUCTIONS,
    VOICE_TOKEN_HEADER,
    VoiceError,
    cancel_voice,
    save_voice_transcript,
    start_voice,
    valid_voice_token,
)
from src.domains.teams.service import can_see
from src.domains.usage.meter import usage_scope
from src.infrastructure.llm.factory import get_llm_provider
from src.infrastructure.voice.vapi import VapiClient, VapiError

# ---------------------------------------------------------------------------
# Services
# ---------------------------------------------------------------------------

_llm = get_llm_provider()

_simulation_service = SimulationService(
    session_repo=session_repo,
    message_repo=message_repo,
    scenario_repo=scenario_repo,
    llm_provider=_llm,
)


# Session factory used by the background evaluation (swapped out in tests).
_session_factory = AsyncSessionLocal

# Voice role-play (swapped out in tests).
_vapi = VapiClient()


# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------

router = APIRouter(
    prefix="/api/v1/simulations",
    tags=["Simulations"],
)

_AUTH_ERRORS: dict[int | str, dict] = {
    401: {"description": "Missing/invalid token, or no organization in the token"},
    403: {"description": "Password change required"},
}


def _tenant_of(ctx: AuthContext) -> UUID:
    if ctx.tenant_id is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Tenant context required",
        )
    return ctx.tenant_id


async def _owned_session(
    db: AsyncSession, ctx: AuthContext, session_id: UUID
) -> Session:
    """The session, if it exists in the caller's organization AND is theirs."""
    session = await session_repo.get(db=db, id=session_id, tenant_id=_tenant_of(ctx))
    if session is None or session.user_id != ctx.user_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Session not found",
        )
    return session


@router.get("/health", include_in_schema=False)
async def simulation_health_check():
    return {
        "status": "ok",
        "domain": "simulations",
    }


async def _check_level_unlocked(
    db: AsyncSession, ctx: AuthContext, scenario_id: UUID
) -> None:
    """Trainees cannot start a scenario whose level is still locked."""
    tenant_id = _tenant_of(ctx)
    scenario = await scenario_repo.get(db=db, id=scenario_id, tenant_id=tenant_id)
    if scenario is None or scenario.is_archived:
        return  # start_session reports the 404
    if not await can_see(db, scenario.id, ctx.user_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Scenario not found"
        )
    scenarios = ScenarioService(scenario_repo)
    progress = await scenarios.user_progress(db, tenant_id, ctx.user_id)
    locked = await scenarios.locked_levels(
        db, tenant_id, progress, for_user=ctx.user_id
    )
    if scenario.difficulty in locked:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=locked[scenario.difficulty],
        )


@router.post(
    "/start",
    response_model=SessionResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Start a role-play session",
    description=(
        "Opens a session for a scenario. The AI customer is configured from the "
        "scenario. Then send the trainee's messages with "
        "`POST /simulations/{session_id}/message`."
    ),
    responses={
        **_AUTH_ERRORS,
        403: {"description": "The scenario's level is still locked for you"},
        404: {"description": "Scenario not found"},
    },
)
async def start_simulation(
    body: StartSessionRequest,
    ctx: Annotated[AuthContext, Depends(get_auth_context)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    if ctx.role == UserRole.TRAINEE:
        await _check_level_unlocked(db, ctx, body.scenario_id)

    try:
        session = await _simulation_service.start_session(
            db=db,
            user_id=ctx.user_id,
            tenant_id=_tenant_of(ctx),
            scenario_id=body.scenario_id,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        )

    return session


@router.post(
    "/{session_id}/message",
    response_model=SendMessageResponse,
    status_code=status.HTTP_200_OK,
    summary="Send a message to the AI customer",
    description=(
        "Saves the trainee's message and returns it together with the AI "
        "customer's reply (usually 2-6 seconds)."
    ),
    responses={
        **_AUTH_ERRORS,
        400: {"description": "The session is no longer active"},
        404: {"description": "Session not found"},
    },
)
async def send_message(
    session_id: UUID,
    body: SendMessageRequest,
    ctx: Annotated[AuthContext, Depends(get_auth_context)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    session = await _owned_session(db, ctx, session_id)
    tenant_id = session.tenant_id

    try:
        with usage_scope(tenant_id, session_id, "conversation"):
            ai_reply, mood = await _simulation_service.send_message(
                db=db,
                tenant_id=tenant_id,
                session_id=session_id,
                user_text=body.content,
            )

    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )

    all_messages = await message_repo.get_by_session(
        db=db,
        tenant_id=tenant_id,
        session_id=session_id,
    )

    conversation_messages = [
        message for message in all_messages if message.role != MessageRole.SYSTEM
    ]

    if len(conversation_messages) < 2:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Conversation messages could not be retrieved.",
        )

    user_message = conversation_messages[-2]

    return SendMessageResponse(
        user_message=user_message,
        ai_reply=ai_reply,
        mood=mood,
    )


async def _end_and_evaluate(
    db: AsyncSession, session: Session, background_tasks: BackgroundTasks
) -> Session:
    """End the session and queue its evaluation (see end_simulation)."""
    session_id = session.id
    try:
        completed_session = await _simulation_service.end_session(
            db=db,
            tenant_id=session.tenant_id,
            session_id=session_id,
        )

    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        )

    # Evaluation runs in the background after the response is sent.
    # The API returns immediately instead of waiting for the LLM.
    if completed_session.status == SessionStatus.COMPLETED:
        background_tasks.add_task(
            run_evaluation,
            session_id,
            session.tenant_id,
            _session_factory,
            _simulation_service.llm_provider,
        )

    return completed_session


@router.post(
    "/{session_id}/end",
    response_model=SessionResponse,
    status_code=status.HTTP_200_OK,
    summary="End the session (evaluation runs in the background)",
    description=(
        "Marks the session `completed` and returns immediately. The AI "
        "evaluation — 7 dimensions (Accuracy, Empathy, Clarity, Policy, "
        "Resolution, De-escalation, Efficiency; 0-100 each) plus strengths, "
        "improvements, missed opportunities and recommendations — is generated "
        "in the background, usually within 10-30 seconds.\n\n"
        "Poll `GET /simulations/{session_id}/evaluation` until it returns 200; "
        "the session's status then becomes `evaluated`.\n\n"
        "Safe to call again: for a `completed` session it queues the evaluation "
        "again (retrying one that failed); an `evaluated` session is unchanged."
    ),
    responses={**_AUTH_ERRORS, 404: {"description": "Session not found"}},
)
async def end_simulation(
    session_id: UUID,
    ctx: Annotated[AuthContext, Depends(get_auth_context)],
    db: Annotated[AsyncSession, Depends(get_db)],
    background_tasks: BackgroundTasks,
):
    session = await _owned_session(db, ctx, session_id)
    return await _end_and_evaluate(db, session, background_tasks)


@router.post(
    "/{session_id}/voice",
    response_model=VoiceStartResponse,
    summary="Start a voice call for the session",
    description=(
        "Creates the AI customer as a Vapi assistant and returns its id. In the "
        "browser, start the call with the Vapi Web SDK: "
        "`vapi.start(assistant_id)`. When the call is over, send its id to "
        "`POST /simulations/{session_id}/voice/end`.\n\n"
        "Calling it again for the same session returns the same assistant.\n\n"
        "On a plan, voice minutes are shared by the organization each month "
        "(`GET /billing/subscription`). When they run out, new calls are "
        "refused (403) and a call stops when the minutes left are used."
    ),
    responses={
        **_AUTH_ERRORS,
        400: {"description": "The session is no longer active"},
        403: {
            "description": "The organization's voice minutes for the month are used up"
        },
        404: {"description": "Session not found"},
        502: {"description": "Vapi could not create the call"},
        503: {"description": "Voice role-play is not configured"},
    },
)
async def start_voice_call(
    session_id: UUID,
    request: Request,
    ctx: Annotated[AuthContext, Depends(get_auth_context)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    if not _vapi.configured:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Voice role-play is not available",
        )
    session = await _owned_session(db, ctx, session_id)
    scenario = await scenario_repo.get(
        db=db, id=session.scenario_id, tenant_id=session.tenant_id
    )
    if scenario is None:
        raise HTTPException(status_code=404, detail="Scenario not found")
    allowance = await billing.voice_allowance(db, session.tenant_id)
    if allowance is not None and allowance.remaining_seconds < 60:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your organization has used all its voice minutes for this "
            "month. Text role-play is still available.",
        )
    try:
        assistant_id = await start_voice(
            db,
            session,
            scenario,
            _public_api_url(request),
            _vapi,
            max_seconds=allowance.remaining_seconds if allowance else None,
        )
    except VoiceError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except VapiError:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not start the voice call. Please try again.",
        )
    return VoiceStartResponse(assistant_id=assistant_id)


@router.post(
    "/{session_id}/voice/cancel",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Drop a prepared voice call that was never started",
    description=(
        "The voice page prepares the call (`POST /simulations/{session_id}/voice`) "
        "as soon as it opens. If the trainee leaves without calling, this removes "
        "the unused Vapi assistant. Does nothing once a call has happened."
    ),
    responses={**_AUTH_ERRORS, 404: {"description": "Session not found"}},
)
async def cancel_voice_call(
    session_id: UUID,
    ctx: Annotated[AuthContext, Depends(get_auth_context)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    session = await _owned_session(db, ctx, session_id)
    await cancel_voice(db, session, _vapi)


@router.post(
    "/{session_id}/voice/end",
    response_model=SessionResponse,
    summary="End a voice session (evaluation runs in the background)",
    description=(
        "Call after the voice call has ended. Saves the call's transcript as the "
        "session's messages, ends the session and queues the evaluation, exactly "
        "like `POST /simulations/{session_id}/end`. Can take a few seconds while "
        "Vapi finishes the transcript. Safe to call again."
    ),
    responses={
        **_AUTH_ERRORS,
        400: {"description": "The call does not belong to this session"},
        404: {"description": "Session not found"},
        502: {"description": "Vapi could not return the call"},
    },
)
async def end_voice_call(
    session_id: UUID,
    body: VoiceEndRequest,
    ctx: Annotated[AuthContext, Depends(get_auth_context)],
    db: Annotated[AsyncSession, Depends(get_db)],
    background_tasks: BackgroundTasks,
):
    session = await _owned_session(db, ctx, session_id)
    if session.status == SessionStatus.IN_PROGRESS:
        try:
            await save_voice_transcript(db, session, body.call_id, _vapi)
        except VoiceError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            )
        except VapiError:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Could not fetch the call. Please try again.",
            )
    return await _end_and_evaluate(db, session, background_tasks)


def _public_api_url(request: Request) -> str:
    """Where Vapi can reach this API: PUBLIC_API_URL, or the address this
    request came to (HTTPS unless it is a local address)."""
    if settings.PUBLIC_API_URL:
        return settings.PUBLIC_API_URL
    base = str(request.base_url).rstrip("/")
    if request.url.hostname not in ("localhost", "127.0.0.1", "testserver", "test"):
        base = "https://" + base.split("://", 1)[-1]
    return base


@router.post(
    "/{session_id}/voice/llm/chat/completions",
    include_in_schema=False,
)
async def voice_customer_turn(
    session_id: UUID,
    body: dict,
    db: Annotated[AsyncSession, Depends(get_db)],
    token: Annotated[str | None, Header(alias=VOICE_TOKEN_HEADER)] = None,
):
    """
    Called by Vapi (not the browser) for every turn of a voice call, in the
    OpenAI chat-completions format. Replies as the customer using the
    session's own prompt, with the same role check as text role-play. Vapi's
    system message is ignored.
    """
    session = await db.get(Session, session_id)
    if session is None or not valid_voice_token(session, token):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)
    if session.status != SessionStatus.IN_PROGRESS:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT)

    stored = await message_repo.get_by_session(
        db=db, tenant_id=session.tenant_id, session_id=session.id
    )
    system_prompt = next(
        (m.content for m in stored if m.role == MessageRole.SYSTEM), ""
    )
    history = [
        {
            "role": "user" if item.get("role") == "user" else "model",
            "content": str(item.get("content") or ""),
        }
        for item in body.get("messages") or []
        if item.get("role") in ("user", "assistant") and item.get("content")
    ]
    if not history or history[-1]["role"] != "user":
        history.append({"role": "user", "content": "(The agent is silent.)"})

    scenario = await scenario_repo.get(
        db=db, id=session.scenario_id, tenant_id=session.tenant_id
    )
    llm = _simulation_service.llm_provider
    prompt = system_prompt + VOICE_INSTRUCTIONS
    tenant_id, session_id = session.tenant_id, session.id
    if body.get("stream"):
        # Sentence by sentence, so the voice starts speaking sooner.
        async def pieces():
            # The reply is generated while the response streams, after this
            # function has returned, so the usage scope is set here.
            with usage_scope(tenant_id, session_id, "voice_conversation"):
                async for piece in stream_customer_reply(
                    llm, scenario, prompt, history, max_tokens=200
                ):
                    yield piece

        return _chat_stream(pieces())
    with usage_scope(tenant_id, session_id, "voice_conversation"):
        _mood, text = await customer_reply(
            llm, scenario, prompt, history, max_tokens=200
        )
    return _chat_completion(text)


def _completion_meta() -> dict:
    return {
        "id": f"chatcmpl-{uuid_lib.uuid4().hex}",
        "created": int(time.time()),
        "model": settings.VAPI_MODEL,
    }


def _chat_completion(text: str) -> dict:
    """The reply in the OpenAI chat-completions format Vapi expects."""
    return {
        **_completion_meta(),
        "object": "chat.completion",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": text},
                "finish_reason": "stop",
            }
        ],
    }


def _chat_stream(pieces) -> StreamingResponse:
    """The reply as OpenAI chat-completion chunks (server-sent events)."""
    meta = _completion_meta()

    def chunk(delta: dict, finish: str | None) -> str:
        data = {
            **meta,
            "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }
        return f"data: {json.dumps(data)}\n\n"

    async def events():
        yield chunk({"role": "assistant", "content": ""}, None)
        async for piece in pieces:
            yield chunk({"content": piece}, None)
        yield chunk({}, "stop")
        yield "data: [DONE]\n\n"

    # Sent as soon as written: no buffering or compression on the way.
    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
    )


@router.get(
    "/{session_id}/evaluation",
    response_model=EvaluationResultDetailResponse,
    status_code=status.HTTP_200_OK,
    summary="Get a session's evaluation",
    description=(
        "Returns 404 with `Evaluation is still being generated.` while the "
        "background evaluation is running — poll every few seconds."
    ),
    responses={
        **_AUTH_ERRORS,
        404: {"description": "Session not found, or evaluation not ready yet"},
    },
)
async def get_evaluation(
    session_id: UUID,
    ctx: Annotated[AuthContext, Depends(get_auth_context)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    session = await _owned_session(db, ctx, session_id)

    evaluation = await eval_result_repo.get_by_session_with_details(
        db=db,
        tenant_id=session.tenant_id,
        session_id=session_id,
    )

    if evaluation is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=(
                "Evaluation is still being generated."
                if session.status == SessionStatus.COMPLETED
                else "Evaluation not found for this session."
            ),
        )

    return evaluation


# ---------------------------------------------------------------------------
# History
# ---------------------------------------------------------------------------


@router.get(
    "/",
    response_model=HistoryPage,
    summary="Your training history",
    description=(
        "Your sessions, newest first, with scenario, status, duration and overall "
        "score. Paginate with `limit`/`offset`; `total` is the number of matching "
        "sessions."
    ),
    responses=_AUTH_ERRORS,
)
async def list_sessions(
    ctx: Annotated[AuthContext, Depends(get_auth_context)],
    db: Annotated[AsyncSession, Depends(get_db)],
    scenario_id: Annotated[
        UUID | None, Query(description="Only sessions for this scenario")
    ] = None,
    session_status: Annotated[
        SessionStatus | None,
        Query(alias="status", description="Only sessions with this status"),
    ] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    return await history.list_history(
        db,
        _tenant_of(ctx),
        ctx.user_id,
        scenario_id=scenario_id,
        status=session_status,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/{session_id}",
    response_model=SessionDetail,
    summary="Get one session with transcript and evaluation",
    description=(
        "A past (or open) session: the full conversation in order and its "
        "evaluation (`null` until the session is evaluated)."
    ),
    responses={**_AUTH_ERRORS, 404: {"description": "Session not found"}},
)
async def get_session(
    session_id: UUID,
    ctx: Annotated[AuthContext, Depends(get_auth_context)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    detail = await history.get_session_detail(
        db, _tenant_of(ctx), ctx.user_id, session_id
    )
    if detail is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Session not found"
        )
    return detail
