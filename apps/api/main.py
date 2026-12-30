"""FastAPI entrypoint and routing for AgentLabyrinth M1 Slice B."""

import asyncio
import logging
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from threading import Lock
from typing import Annotated
from uuid import UUID, uuid4

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import JsonValue, ValidationError

from apps.api import evaluation_queue, gridworld_worker
from apps.api.approval_preview import router as approval_preview_router
from apps.api.cooperative import (
    CooperativeComparisons,
    CooperativeList,
    CooperativeStart,
    CooperativeView,
)
from apps.api.gridworld_batch import BatchList, BatchRequest, BatchView
from apps.api.harbor import router as harbor_router
from apps.api.interactive import (
    ApprovalDecision,
    ContinueRequest,
    ExecutionView,
    InteractiveRequest,
)
from apps.api.lab_history import HistoryTiming
from apps.api.schemas import (
    CreateEpisodeRequest,
    CreateEpisodeReviewRequest,
    CreateExperimentRequest,
    CreateGridWorldReviewRequest,
    EpisodeResponse,
    EpisodeReviewListResponse,
    EpisodeReviewPartialListResponse,
    EpisodeReviewResponse,
    ErrorResponse,
    ExperimentDashboardResponse,
    ExperimentJobState,
    ExperimentProgressResponse,
    ExperimentResponse,
    GridWorldComparisonResponse,
    GridWorldExecutionView,
    GridWorldMCPInterrupted,
    GridWorldRealExecutionView,
    GridWorldReviewListResponse,
    MetaResponse,
)
from apps.api.service import DEFAULT_ARTIFACTS_DIR, EpisodeService, ExperimentJobStopped
from packages.application.experiment import ExperimentTokenBudgetError, ReferenceCostBudgetExceeded
from packages.application.gridworld_review import PairReview
from packages.domain.models import TraceEvent
from packages.environments.cold_chain import AllowedView, Mode
from packages.infrastructure.cooperative_store import CooperativeComparisonRecord
from packages.providers.deepseek import DEEPSEEK_MODEL, configured_deepseek_model
from packages.runtime.session import EpisodeSuspended


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[dict[str, object]]:
    """Optionally keep synchronous Fake GridWorld saves off the HTTP event loop."""
    thread = os.environ.get("AGENTLABYRINTH_FAKE_GRIDWORLD_THREAD") == "1"
    direct = os.environ.get("AGENTLABYRINTH_GRIDWORLD_WORKER") == "1"
    if os.environ.get("AGENTLABYRINTH_GRIDWORLD_QUEUE") == "1":
        if direct or thread or os.environ.get("AGENTLABYRINTH_WORKER_LAB") != "1":
            raise RuntimeError("Queue mode requires the isolated lab without another worker")
        from apps.api.gridworld_queue import dispatcher

        async with dispatcher(get_episode_service()) as queue:
            yield {"gridworld_queue": queue}
        return
    if direct:
        if thread or os.environ.get("AGENTLABYRINTH_WORKER_LAB") != "1":
            raise RuntimeError("The direct worker requires the isolated lab without thread mode")
        async with httpx.AsyncClient(
            base_url="http://gridworker:8100", timeout=httpx.Timeout(60, connect=3), trust_env=False
        ) as client:
            yield {"gridworld_client": client}
        return
    if not thread:
        yield {}
        return
    # One loop per API process. Create and close it on its owning thread.
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="gridworld-fake") as worker:
        runner = asyncio.Runner()
        loop = await asyncio.wrap_future(worker.submit(runner.get_loop))
        running = worker.submit(loop.run_forever)
        try:
            yield {"gridworld_loop": loop}
        finally:
            loop.call_soon_threadsafe(loop.stop)
            await asyncio.wrap_future(worker.submit(runner.close))
            running.result()


app = FastAPI(
    title="AgentLabyrinth API",
    description="Minimal local single-user API for ToolLab Episode execution and trace inspection.",
    version="1.0.0",
    lifespan=lifespan,
)

LOCAL_BROWSER_ORIGINS = [
    f"http://{host}:{port}"
    for host in ("127.0.0.1", "localhost", "[::1]")
    for port in (5173, 4173, 8000)
]
e2e_web_port = os.environ.get("AGENTLABYRINTH_E2E_WEB_PORT")
if e2e_web_port is not None:
    try:
        e2e_port = int(e2e_web_port)
    except ValueError as exc:
        raise RuntimeError("AGENTLABYRINTH_E2E_WEB_PORT must be an integer") from exc
    if not 1 <= e2e_port <= 65535:
        raise RuntimeError("AGENTLABYRINTH_E2E_WEB_PORT must be between 1 and 65535")
    e2e_origin = f"http://127.0.0.1:{e2e_port}"
    if e2e_origin not in LOCAL_BROWSER_ORIGINS:
        LOCAL_BROWSER_ORIGINS.append(e2e_origin)

app.add_middleware(
    CORSMiddleware,
    allow_origins=LOCAL_BROWSER_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type"],
)


@app.middleware("http")
async def require_local_browser_origin(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """Reject foreign browser requests before reads or credential-bearing execution."""
    origin = request.headers.get("origin")
    if origin is not None and origin not in LOCAL_BROWSER_ORIGINS:
        error = ErrorResponse(
            request_id=uuid4(),
            error_code="ORIGIN_NOT_ALLOWED",
            message="Use the local AgentLabyrinth frontend to access this API.",
        )
        return JSONResponse(status_code=403, content=error.model_dump(mode="json"))
    if os.environ.get("AGENTLABYRINTH_WORKER_LAB") == "1":
        evaluation = evaluation_queue.enabled() and request.url.path == evaluation_queue.PATH
        if (
            request.method == "POST"
            and request.url.path != "/api/v1/episodes/stream"
            and not evaluation
        ):
            return JSONResponse(status_code=403, content={"detail": "Offline tutorial lab only"})
        timing = None
        if request.method == "GET" and request.headers.get("x-lab-history-timing") == "1":
            timing = HistoryTiming()
            request.state.history_timing = timing
        response = await call_next(request)
        if timing and timing.resumed and response.status_code == 200:
            response.headers["Server-Timing"] = timing.server_timing()
        if (
            hasattr(request.state, "gridworld_queue")
            and os.getenv("AGENTLABYRINTH_PG_DISPATCH") == "1"
        ):
            response.headers["X-Tutorial-Reconnect"] = "1"
        response.headers["X-Worker-Lab"] = (
            "queue"
            if hasattr(request.state, "gridworld_queue")
            else "direct"
            if hasattr(request.state, "gridworld_client")
            else "thread"
            if hasattr(request.state, "gridworld_loop")
            else "api"
        )
        return response
    return await call_next(request)


app.include_router(harbor_router)


if os.environ.get("AGENTLABYRINTH_APPROVAL_PREVIEW") == "1":
    app.include_router(approval_preview_router)


_default_service: EpisodeService | None = None
_service_lock = Lock()
_stream_runs: set[asyncio.Task[None]] = set()
_experiment_jobs: dict[UUID, asyncio.Task[None]] = {}
_experiment_slots = asyncio.Semaphore(2)


async def _run_experiment_job(
    service: EpisodeService,
    experiment_id: UUID,
) -> None:
    """Run one durable job; each Experiment retains serial paired execution."""
    try:
        async with _experiment_slots:
            current = service.get_experiment_job(experiment_id)
            service.update_experiment_job(
                experiment_id,
                status="running",
                requested_action=current.requested_action if current else None,
            )
            await service.resume_experiment_job(experiment_id)
            service.update_experiment_job(experiment_id, status="completed")
    except ExperimentJobStopped as exc:
        service.update_experiment_job(
            experiment_id, status="paused" if exc.action == "pause" else "cancelled"
        )
    except ReferenceCostBudgetExceeded:
        service.update_experiment_job(
            experiment_id, status="failed", error_code="REFERENCE_COST_BUDGET_EXCEEDED"
        )
    except ExperimentTokenBudgetError as exc:
        service.update_experiment_job(experiment_id, status="failed", error_code=exc.code)
    except Exception:
        service.update_experiment_job(
            experiment_id, status="failed", error_code="EXPERIMENT_FAILED"
        )


def _schedule_experiment_job(service: EpisodeService, experiment_id: UUID) -> None:
    task = asyncio.create_task(_run_experiment_job(service, experiment_id))
    _experiment_jobs[experiment_id] = task
    task.add_done_callback(lambda _: _experiment_jobs.pop(experiment_id, None))


def get_episode_service() -> EpisodeService:
    """Dependency provider for EpisodeService."""
    global _default_service
    if _default_service is not None:
        return _default_service
    # Concurrent first requests can arrive on different FastAPI worker threads.
    with _service_lock:
        if _default_service is None:
            if os.environ.get("AGENTLABYRINTH_WORKER_LAB") == "1":
                _default_service = gridworld_worker.lab_service()
            else:
                _default_service = EpisodeService(
                    live_model_catalog=True,
                    database_path=DEFAULT_ARTIFACTS_DIR / "agentlabyrinth.sqlite3",
                )
        return _default_service


if evaluation_queue.enabled() and os.getenv("AGENTLABYRINTH_GRIDWORLD_QUEUE") == "1":
    from sqlalchemy import Engine

    from apps.api.gridworld_queue import registry

    def evaluation_registry(service: EpisodeService) -> Engine:
        engine = registry(service)
        if not isinstance(engine, Engine):
            raise HTTPException(404)
        return engine

    if os.getenv("AGENTLABYRINTH_MONITORING") == "1":
        from apps.api.lab_metrics import render_metrics

        @app.get("/metrics", include_in_schema=False)
        async def metrics(
            request: Request, service: Annotated[EpisodeService, Depends(get_episode_service)]
        ) -> Response:
            """Expose only fixed aggregate series inside the isolated monitoring stack."""
            payload = await render_metrics(
                evaluation_registry(service), request.state.gridworld_queue[0]
            )
            return Response(
                payload,
                media_type="text/plain; version=0.0.4",
                headers={"Cache-Control": "no-store"},
            )

    @app.post(evaluation_queue.PATH, status_code=202)
    async def submit_evaluation(
        req: evaluation_queue.EvaluationRequest,
        request: Request,
        service: Annotated[EpisodeService, Depends(get_episode_service)],
    ) -> evaluation_queue.EvaluationView:
        """Register one isolated offline batch or Judge without waiting for execution."""
        engine = evaluation_registry(service)
        try:
            await asyncio.to_thread(evaluation_queue.submit, engine, req)
        except ValueError as exc:
            raise HTTPException(409, detail=str(exc)) from exc
        request.state.gridworld_queue[1].set()
        return await read_evaluation(req.request_id, service)

    @app.get(evaluation_queue.PATH + "/{request_id}")
    async def read_evaluation(
        request_id: UUID,
        service: Annotated[EpisodeService, Depends(get_episode_service)],
    ) -> evaluation_queue.EvaluationView:
        """Read progress without claiming, dispatching or retrying anything."""
        view = await asyncio.to_thread(
            evaluation_queue.read, evaluation_registry(service), service, request_id
        )
        if view is None:
            raise HTTPException(404, "Unknown evaluation request")
        return view


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    """Handle schema validation errors without leaking internal path details."""
    req_id = uuid4()
    err = ErrorResponse(
        schema_version="1.0",
        request_id=req_id,
        error_code="VALIDATION_ERROR",
        message="Invalid request payload or prohibited parameter values.",
    )
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        content=err.model_dump(mode="json"),
    )


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
    """Handle explicit HTTP exceptions with sanitized ErrorResponse structure."""
    req_id = uuid4()
    err = ErrorResponse(
        schema_version="1.0",
        request_id=req_id,
        error_code="REQUEST_FAILED",
        message=(
            "Stored data is invalid or unavailable."
            if isinstance(exc.__cause__, (ValidationError, OSError, UnicodeError))
            else str(exc.detail)
        ),
    )
    return JSONResponse(
        status_code=exc.status_code,
        content=err.model_dump(mode="json"),
    )


@app.exception_handler(Exception)
async def generic_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """Catch-all exception handler preventing system paths or raw upstream leakage."""
    req_id = uuid4()
    err = ErrorResponse(
        schema_version="1.0",
        request_id=req_id,
        error_code="INTERNAL_SERVER_ERROR",
        message="An internal server error occurred while processing the request.",
    )
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content=err.model_dump(mode="json"),
    )


@app.get(
    "/api/v1/meta",
    response_model=MetaResponse,
    summary="Get available models, tasks, and system defaults",
)
async def get_meta(
    service: Annotated[EpisodeService, Depends(get_episode_service)],
) -> MetaResponse:
    """Return available models, tasks, and system default choices."""
    meta = await asyncio.to_thread(service.get_meta)
    if os.environ.get("AGENTLABYRINTH_WORKER_LAB") == "1":
        models = [m for m in meta.models if m.provider == "fake"]
        return meta.model_copy(update={"models": models, "default_model": models[0].id})
    return meta


def require_interactive_write(request: Request) -> None:
    if (
        request.headers.get("origin") not in LOCAL_BROWSER_ORIGINS
        or request.headers.get("content-type", "").split(";")[0].strip().lower()
        != "application/json"
    ):
        raise HTTPException(403, "请从本机工作台操作并使用 JSON 请求。")


async def interactive_view(service: EpisodeService, episode_id: UUID) -> ExecutionView:
    try:
        return await asyncio.to_thread(service.interactive.snapshot, episode_id)
    except FileNotFoundError:
        raise HTTPException(404, "找不到这次交互运行。") from None
    except Exception:
        raise HTTPException(409, "运行记录或审批绑定未能核对，请检查保存记录。") from None


@app.post(
    "/api/v1/episodes/interactive",
    status_code=202,
    response_model=ExecutionView,
    dependencies=[Depends(require_interactive_write)],
)
async def start_interactive(
    payload: InteractiveRequest, service: Annotated[EpisodeService, Depends(get_episode_service)]
) -> ExecutionView:
    try:
        episode_id = await asyncio.to_thread(
            service.start_interactive,
            payload.model if payload.provider != "fake" else None,
            payload.provider,
        )
    except ValueError:
        raise HTTPException(422, "请选择当前已配置的审批运行模型。") from None
    service.interactive.schedule(episode_id, initial=True)
    return await interactive_view(service, episode_id)


@app.get(
    "/api/v1/episodes/{episode_id}/execution",
    response_model=ExecutionView | GridWorldExecutionView | GridWorldRealExecutionView,
)
async def get_execution(
    episode_id: UUID, service: Annotated[EpisodeService, Depends(get_episode_service)]
) -> ExecutionView | GridWorldExecutionView | GridWorldRealExecutionView:
    try:
        gridworld = await asyncio.to_thread(service.gridworld_mcp_execution, episode_id)
    except (ValueError, OSError):
        raise HTTPException(409, "保存的运行记录无法核对。") from None
    if gridworld is not None:
        return gridworld
    return await interactive_view(service, episode_id)


@app.post(
    "/api/v1/episodes/{episode_id}/approval",
    status_code=202,
    response_model=ExecutionView,
    dependencies=[Depends(require_interactive_write)],
)
async def decide_execution(
    episode_id: UUID,
    payload: ApprovalDecision,
    service: Annotated[EpisodeService, Depends(get_episode_service)],
) -> ExecutionView:
    try:
        await asyncio.to_thread(service.interactive.decide, episode_id, payload)
        service.interactive.schedule(episode_id)
    except Exception:
        raise HTTPException(409, "决定未能确认，请先重新读取原审批；不会另建提议。") from None
    return await interactive_view(service, episode_id)


@app.post(
    "/api/v1/episodes/{episode_id}/continue",
    status_code=202,
    response_model=ExecutionView,
    dependencies=[Depends(require_interactive_write)],
)
async def continue_execution(
    episode_id: UUID,
    payload: ContinueRequest,
    service: Annotated[EpisodeService, Depends(get_episode_service)],
) -> ExecutionView:
    await interactive_view(service, episode_id)
    try:
        service.interactive.schedule(episode_id)
    except ValueError:
        raise HTTPException(409, "模型请求阶段已中断，无法从这个位置继续。") from None
    return await interactive_view(service, episode_id)


def _cooperative(service: EpisodeService) -> CooperativeComparisons:
    if service.cooperative is None:
        raise HTTPException(503, "协作实验需要启用 SQLite。")
    return service.cooperative


async def _load_cooperative(
    manager: CooperativeComparisons, comparison_id: UUID
) -> CooperativeComparisonRecord:
    try:
        return await asyncio.to_thread(manager.load, comparison_id)
    except FileNotFoundError:
        raise HTTPException(404, "找不到该协作实验。") from None
    except (ValueError, OSError):
        raise HTTPException(409, "协作实验的保存记录无法核对。") from None


@app.post(
    "/api/v1/cooperative-comparisons",
    status_code=202,
    dependencies=[Depends(require_interactive_write)],
)
async def start_cooperative(
    payload: CooperativeStart, service: Annotated[EpisodeService, Depends(get_episode_service)]
) -> CooperativeView:
    manager = _cooperative(service)
    real = payload.provider == "deepseek"
    active = configured_deepseek_model()
    if real and not active:
        raise HTTPException(400, "请先在服务端配置 DeepSeek API Key。")
    record = await asyncio.to_thread(
        manager.store.create, payload.task_id, team_only=real, model_id=active or DEEPSEEK_MODEL
    )
    manager.schedule(record.comparison_id)
    return manager.view(record)


@app.get("/api/v1/cooperative-comparisons")
async def list_cooperative(
    service: Annotated[EpisodeService, Depends(get_episode_service)],
) -> CooperativeList:
    manager = _cooperative(service)
    records, unreadable = await asyncio.to_thread(manager.recent)
    return CooperativeList(
        items=[manager.view(record) for record in records], skipped_count=unreadable
    )


@app.get("/api/v1/cooperative-comparisons/{comparison_id}")
async def get_cooperative(
    comparison_id: UUID, service: Annotated[EpisodeService, Depends(get_episode_service)]
) -> CooperativeView:
    manager = _cooperative(service)
    return manager.view(await _load_cooperative(manager, comparison_id))


@app.post(
    "/api/v1/cooperative-comparisons/{comparison_id}/resume",
    status_code=202,
    dependencies=[Depends(require_interactive_write)],
)
async def resume_cooperative(
    comparison_id: UUID, service: Annotated[EpisodeService, Depends(get_episode_service)]
) -> CooperativeView:
    manager = _cooperative(service)
    record = await _load_cooperative(manager, comparison_id)
    if record.model.provider == "deepseek":
        raise HTTPException(409, "已保存的真实对照只读。")
    if not record.completed:
        try:
            manager.schedule(comparison_id, resume=True)
        except ValueError:
            raise HTTPException(409, "协作实验正在运行。") from None
    return manager.view(record)


@app.get("/api/v1/cooperative-comparisons/{comparison_id}/runs/{mode}")
async def replay_cooperative(
    comparison_id: UUID,
    mode: Mode,
    service: Annotated[EpisodeService, Depends(get_episode_service)],
    view: AllowedView = "observer",
    through_turn: int | None = None,
) -> dict[str, JsonValue]:
    manager = _cooperative(service)
    try:
        return await asyncio.to_thread(manager.replay, comparison_id, mode, view, through_turn)
    except FileNotFoundError:
        raise HTTPException(404, "找不到该协作实验。") from None
    except (ValueError, OSError):
        raise HTTPException(409, "回放位置、角色或保存记录无法核对。") from None


@app.post(
    "/api/v1/episodes",
    response_model=EpisodeResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Execute a ToolLab episode and persist its artifact",
)
async def create_episode(
    req: CreateEpisodeRequest,
    service: Annotated[EpisodeService, Depends(get_episode_service)],
) -> EpisodeResponse:
    """Run an episode using the requested model or scenario, saving the resulting trace."""
    if req.schema_version == "1.9":
        raise HTTPException(422, "GridWorld MCP requires POST /api/v1/episodes/stream")
    try:
        artifact = await service.execute_episode(req)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Episode execution encountered an unexpected runtime failure.",
        ) from exc

    return EpisodeResponse(
        schema_version="1.0",
        request_id=req.request_id,
        artifact=artifact,
    )


@app.post("/api/v1/episodes/stream", summary="Run one episode with live Trace events")
async def stream_episode(
    req: CreateEpisodeRequest,
    request: Request,
    service: Annotated[EpisodeService, Depends(get_episode_service)],
) -> StreamingResponse:
    """Stream recorded events while independently completing and saving the episode."""
    if os.environ.get("AGENTLABYRINTH_WORKER_LAB") == "1" and not gridworld_worker.eligible(req):
        raise HTTPException(403, "Offline tutorial lab only")
    events: asyncio.Queue[tuple[str, str]] = asyncio.Queue()

    episode_id: UUID | None = None

    def publish(event: TraceEvent) -> None:
        nonlocal episode_id
        episode_id = event.episode_id
        events.put_nowait(("trace", event.model_dump_json()))

    async def run() -> None:
        try:
            worker = getattr(request.state, "gridworld_loop", None)
            client = getattr(request.state, "gridworld_client", None)
            queue = getattr(request.state, "gridworld_queue", None)
            if queue is not None:
                from apps.api.gridworld_queue import relay

                artifact = await relay(
                    queue,
                    service,
                    req,
                    publish,
                    background=request.headers.get("x-lab-background") == "1",
                )
            elif client is not None and gridworld_worker.eligible(req):
                artifact = await gridworld_worker.relay(client, service, req, publish)
            elif worker is not None and req.suite == "gridworld" and req.provider == "fake":
                http_loop = asyncio.get_running_loop()

                def forward(event: TraceEvent) -> None:
                    http_loop.call_soon_threadsafe(publish, event)

                future = asyncio.run_coroutine_threadsafe(
                    service.execute_episode(req, on_event=forward), worker
                )
                artifact = await asyncio.wrap_future(future)
            else:
                artifact = await service.execute_episode(req, on_event=publish)
            response = EpisodeResponse(request_id=req.request_id, artifact=artifact)
            events.put_nowait(("complete", response.model_dump_json()))
        except EpisodeSuspended as exc:
            if req.schema_version != "1.9" or episode_id is None:
                raise
            if exc.state.pending_gridworld_action is None:
                raise
            events.put_nowait(
                (
                    "interrupted",
                    GridWorldMCPInterrupted(
                        request_id=req.request_id, episode_id=episode_id
                    ).model_dump_json(),
                )
            )
        except ValueError as exc:
            events.put_nowait(
                (
                    "error",
                    ErrorResponse(
                        request_id=req.request_id,
                        error_code="VALIDATION_ERROR",
                        message=(
                            "Stored data is invalid or unavailable."
                            if isinstance(exc, (ValidationError, UnicodeError))
                            else str(exc)
                        ),
                    ).model_dump_json(),
                )
            )
        except Exception as exc:
            if os.environ.get("AGENTLABYRINTH_WORKER_LAB") == "1":
                logging.getLogger(__name__).warning(
                    "Lab stream failed request=%s episode=%s type=%s code=%s",
                    req.request_id,
                    episode_id,
                    type(exc).__name__,
                    getattr(exc, "sqlite_errorname", "unknown"),
                )
            events.put_nowait(
                (
                    "error",
                    ErrorResponse(
                        request_id=req.request_id,
                        error_code="INTERNAL_ERROR",
                        message="Episode execution failed.",
                    ).model_dump_json(),
                )
            )
        finally:
            events.put_nowait(("done", ""))

    task = asyncio.create_task(run())
    _stream_runs.add(task)
    task.add_done_callback(_stream_runs.discard)

    async def stream() -> AsyncIterator[str]:
        while True:
            kind, payload = await events.get()
            if kind == "done":
                break
            yield f"event: {kind}\ndata: {payload}\n\n"

    return _episode_stream(stream())


def _episode_stream(events: AsyncIterator[str]) -> StreamingResponse:
    return StreamingResponse(
        events,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/v1/gridworld/requests/{request_id}/stream", include_in_schema=False)
async def observe_tutorial(
    request_id: UUID,
    request: Request,
    service: Annotated[EpisodeService, Depends(get_episode_service)],
    after: Annotated[int, Query(ge=0)] = 0,
) -> StreamingResponse:
    """Reconnect to one registered offline tutorial without resubmitting it."""
    queue = getattr(request.state, "gridworld_queue", None)
    if queue is None or os.getenv("AGENTLABYRINTH_PG_DISPATCH") != "1":
        raise HTTPException(404)
    from sqlalchemy import Engine

    from apps.api import gridworld_queue, postgres_admission

    engine = gridworld_queue.registry(service)
    if not isinstance(engine, Engine):
        raise HTTPException(404)
    episode = await asyncio.to_thread(postgres_admission.episode_for_request, engine, request_id)
    if episode is None:
        raise HTTPException(404, "Unknown tutorial request")

    async def stream() -> AsyncIterator[str]:
        try:
            async for item in gridworld_queue.follow(
                engine, queue[0], service, str(episode), after=after
            ):
                if isinstance(item, TraceEvent):
                    yield f"event: trace\ndata: {item.model_dump_json()}\n\n"
                else:
                    result = EpisodeResponse(request_id=request_id, artifact=item)
                    yield f"event: complete\ndata: {result.model_dump_json()}\n\n"
        except Exception:
            error = ErrorResponse(
                request_id=request_id,
                error_code="INTERNAL_ERROR",
                message="无法核对运行进度，未重新提交任务。",
            )
            yield f"event: error\ndata: {error.model_dump_json()}\n\n"

    return _episode_stream(stream())


@app.get(
    "/api/v1/episodes/resumable",
    response_model=list[UUID],
    summary="List unfinished ToolLab episodes from an earlier API instance",
)
async def list_resumable_episodes(
    service: Annotated[EpisodeService, Depends(get_episode_service)],
) -> list[UUID]:
    """Return IDs that can safely be resumed after an API restart."""
    return await asyncio.to_thread(service.resumable_episode_ids)


@app.post(
    "/api/v1/episodes/{episode_id}/resume",
    response_model=EpisodeResponse,
    summary="Resume an unfinished ToolLab episode from an earlier API instance",
)
async def resume_episode(
    episode_id: UUID,
    service: Annotated[EpisodeService, Depends(get_episode_service)],
) -> EpisodeResponse | JSONResponse:
    """Continue an existing Episode ID using its saved provenance and Trace."""
    try:
        artifact = await service.resume_episode(episode_id)
    except EpisodeSuspended:
        return JSONResponse(
            status_code=409,
            content=ErrorResponse(
                request_id=uuid4(),
                error_code="GRIDWORLD_MCP_UNAVAILABLE",
                message="MCP 尚未连接。已保存当前动作，请恢复服务后继续这一局。",
            ).model_dump(mode="json"),
        )
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Episode resume encountered an unexpected failure.",
        ) from exc
    return EpisodeResponse(request_id=uuid4(), artifact=artifact)


@app.get(
    "/api/v1/episodes/gridworld-comparison",
    response_model=GridWorldComparisonResponse,
    summary="List recent saved GridWorld results for model comparison",
)
async def gridworld_comparison(
    service: Annotated[EpisodeService, Depends(get_episode_service)],
) -> GridWorldComparisonResponse:
    return await asyncio.to_thread(service.gridworld_comparison)


@app.post("/api/v1/gridworld-batches", response_model=BatchView, status_code=202)
async def start_gridworld_batch(
    req: BatchRequest, service: Annotated[EpisodeService, Depends(get_episode_service)]
) -> BatchView:
    try:
        return await service.start_gridworld_batch()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/v1/gridworld-batches", response_model=BatchList)
async def gridworld_batches(
    service: Annotated[EpisodeService, Depends(get_episode_service)],
    batch_id: UUID | None = None,
) -> BatchList:
    return await asyncio.to_thread(service.gridworld_batches, batch_id)


@app.post(
    "/api/v1/gridworld-comparison-reviews",
    response_model=PairReview,
    status_code=status.HTTP_201_CREATED,
)
async def create_gridworld_review(
    req: CreateGridWorldReviewRequest,
    service: Annotated[EpisodeService, Depends(get_episode_service)],
) -> PairReview:
    try:
        return await service.create_gridworld_review(req)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/v1/gridworld-comparison-reviews", response_model=GridWorldReviewListResponse)
async def list_gridworld_reviews(
    episode_a: UUID,
    episode_b: UUID,
    service: Annotated[EpisodeService, Depends(get_episode_service)],
) -> GridWorldReviewListResponse:
    try:
        return await asyncio.to_thread(service.list_gridworld_reviews, episode_a, episode_b)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get(
    "/api/v1/episodes/{episode_id}",
    response_model=EpisodeResponse,
    summary="Retrieve a previously executed episode by UUID without invoking models",
)
async def get_episode(
    episode_id: UUID,
    request: Request,
    service: Annotated[EpisodeService, Depends(get_episode_service)],
) -> EpisodeResponse:
    """Read a saved artifact by its strictly validated UUID."""
    timing: HistoryTiming | None = getattr(request.state, "history_timing", None)
    if timing is None:
        artifact = await asyncio.to_thread(service.get_episode, episode_id)
    else:
        artifact = await timing.read(service.get_episode, episode_id)
    if artifact is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Episode '{episode_id}' not found.",
        )

    return EpisodeResponse(
        schema_version="1.0",
        request_id=uuid4(),
        artifact=artifact,
    )


@app.post(
    "/api/v1/episode-reviews",
    response_model=EpisodeReviewResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create an explicit post-hoc Episode review",
)
async def create_episode_review(
    req: CreateEpisodeReviewRequest,
    service: Annotated[EpisodeService, Depends(get_episode_service)],
) -> EpisodeReviewResponse:
    """Create one versioned human, Fake or explicitly selected real Judge review."""
    try:
        review = await service.create_episode_review(req)
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return EpisodeReviewResponse(request_id=req.request_id, review=review)


@app.get(
    "/api/v1/episode-reviews/{review_id}",
    response_model=EpisodeReviewResponse,
    summary="Read one saved Episode review without invoking a Judge",
)
async def get_episode_review(
    review_id: UUID,
    service: Annotated[EpisodeService, Depends(get_episode_service)],
) -> EpisodeReviewResponse:
    """Read and source-check one immutable review."""
    try:
        review = await asyncio.to_thread(service.get_episode_review, review_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if review is None:
        raise HTTPException(status_code=404, detail=f"Review '{review_id}' not found.")
    return EpisodeReviewResponse(request_id=uuid4(), review=review)


@app.get(
    "/api/v1/episodes/{episode_id}/reviews",
    response_model=EpisodeReviewListResponse | EpisodeReviewPartialListResponse,
    summary="List saved reviews for one Episode without invoking a Judge",
)
async def list_episode_reviews(
    episode_id: UUID,
    service: Annotated[EpisodeService, Depends(get_episode_service)],
    include_integrity: bool = False,
) -> EpisodeReviewListResponse | EpisodeReviewPartialListResponse:
    """Return only persisted reviews for the requested source Episode."""
    try:
        if include_integrity:
            reviews, unreadable = await asyncio.to_thread(
                service.list_episode_reviews_partial, episode_id
            )
            return EpisodeReviewPartialListResponse(
                request_id=uuid4(),
                episode_id=episode_id,
                reviews=reviews,
                unreadable_count=unreadable,
            )
        reviews = await asyncio.to_thread(service.list_episode_reviews, episode_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return EpisodeReviewListResponse(request_id=uuid4(), episode_id=episode_id, reviews=reviews)


@app.post(
    "/api/v1/episodes/{episode_id}/rerun",
    response_model=EpisodeResponse,
    status_code=status.HTTP_201_CREATED,
)
async def rerun_failed_episode(
    episode_id: UUID,
    service: Annotated[EpisodeService, Depends(get_episode_service)],
) -> EpisodeResponse:
    """Explicitly rerun one failed Episode with a new ID and saved lineage."""
    try:
        artifact = await service.rerun_failed_episode(episode_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return EpisodeResponse(request_id=uuid4(), artifact=artifact)


@app.post(
    "/api/v1/experiments",
    response_model=ExperimentResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Execute a paired comparison experiment (Baseline vs Recovery)",
)
async def create_experiment(
    req: CreateExperimentRequest,
    service: Annotated[EpisodeService, Depends(get_episode_service)],
) -> ExperimentResponse:
    """Run paired episodes serially and return the aggregated ExperimentArtifact."""
    try:
        artifact = await service.execute_experiment(req)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Experiment execution encountered an unexpected runtime failure.",
        ) from exc

    return ExperimentResponse(
        schema_version="1.0",
        request_id=req.request_id,
        experiment=artifact,
    )


@app.post(
    "/api/v1/experiments/jobs",
    response_model=ExperimentJobState,
    status_code=status.HTTP_202_ACCEPTED,
)
async def start_experiment_job(
    req: CreateExperimentRequest,
    service: Annotated[EpisodeService, Depends(get_episode_service)],
) -> ExperimentJobState:
    """Queue a bounded background Experiment with a stable, client-known ID."""
    try:
        plan = await service.prepare_experiment(req, experiment_id=req.request_id)
        state = service.reserve_experiment_job(req.request_id, plan)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    _schedule_experiment_job(service, req.request_id)
    return state


@app.get("/api/v1/experiments/jobs/resumable", response_model=list[UUID])
async def list_resumable_experiment_jobs(
    service: Annotated[EpisodeService, Depends(get_episode_service)],
) -> list[UUID]:
    """Discover stopped jobs after a refresh or API process restart."""
    saved_ids = await asyncio.to_thread(service.resumable_experiment_job_ids)
    return [experiment_id for experiment_id in saved_ids if experiment_id not in _experiment_jobs]


@app.get("/api/v1/experiments/jobs/{experiment_id}", response_model=ExperimentJobState)
async def get_experiment_job(
    experiment_id: UUID,
    service: Annotated[EpisodeService, Depends(get_episode_service)],
) -> ExperimentJobState:
    """Report persisted state; an orphaned running job is an interruption."""
    # A job can finish while its earlier running snapshot is read off-loop.
    active_at_start = experiment_id in _experiment_jobs
    state = await asyncio.to_thread(service.get_experiment_job, experiment_id)
    if state is None:
        raise HTTPException(status_code=404, detail="Experiment job not found")
    if (
        state.status in {"queued", "running"}
        and not active_at_start
        and experiment_id not in _experiment_jobs
    ):
        latest = await asyncio.to_thread(service.get_experiment_job, experiment_id)
        if latest is None:
            raise HTTPException(status_code=404, detail="Experiment job not found")
        if latest != state or experiment_id in _experiment_jobs:
            return latest
        return state.model_copy(update={"status": "interrupted"})
    return state


@app.post("/api/v1/experiments/jobs/{experiment_id}/{action}", response_model=ExperimentJobState)
async def control_experiment_job(
    experiment_id: UUID,
    action: str,
    service: Annotated[EpisodeService, Depends(get_episode_service)],
) -> ExperimentJobState:
    """Pause, cancel, or resume a job without changing completed Episode artifacts."""
    if action == "resume":
        state = service.get_experiment_job(experiment_id)
        if state is None or state.status not in {"paused", "interrupted", "queued", "running"}:
            raise HTTPException(status_code=409, detail="Job is not resumable")
        if experiment_id in _experiment_jobs:
            raise HTTPException(status_code=409, detail="Job is already active")
        try:
            plan = service.get_experiment_plan(experiment_id)
            if plan is None:
                raise HTTPException(status_code=409, detail="Experiment plan is unavailable")
            if plan.experiment_id != experiment_id:
                raise ValueError("Foreign experiment plan")
        except ValueError as exc:
            raise HTTPException(status_code=409, detail="Experiment plan is invalid") from exc
        queued = service.update_experiment_job(experiment_id, status="queued")
        _schedule_experiment_job(service, experiment_id)
        return queued
    if action == "cancel" and experiment_id not in _experiment_jobs:
        state = service.get_experiment_job(experiment_id)
        if state is not None and state.status in {"queued", "running", "paused", "interrupted"}:
            return service.update_experiment_job(experiment_id, status="cancelled")
    try:
        return service.request_experiment_action(experiment_id, action)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get(
    "/api/v1/experiments",
    response_model=ExperimentDashboardResponse,
    summary="Summarize completed experiments from saved artifacts",
)
async def list_experiments(
    service: Annotated[EpisodeService, Depends(get_episode_service)],
) -> ExperimentDashboardResponse:
    """Read the local experiment index without running a model."""
    return await asyncio.to_thread(service.experiment_dashboard)


@app.get(
    "/api/v1/experiments/resumable",
    response_model=list[UUID],
    summary="List unfinished paired experiments from an earlier API instance",
)
async def list_resumable_experiments(
    service: Annotated[EpisodeService, Depends(get_episode_service)],
) -> list[UUID]:
    """Return persisted experiment plans that can continue with their original IDs."""
    return await asyncio.to_thread(service.resumable_experiment_ids)


@app.post(
    "/api/v1/experiments/{experiment_id}/resume",
    response_model=ExperimentResponse,
    summary="Resume an unfinished paired experiment",
)
async def resume_experiment(
    experiment_id: UUID,
    service: Annotated[EpisodeService, Depends(get_episode_service)],
) -> ExperimentResponse:
    """Continue remaining matrix cells and reuse completed Episode artifacts."""
    try:
        artifact = await service.resume_experiment(experiment_id)
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Experiment resume encountered an unexpected failure.",
        ) from exc
    return ExperimentResponse(request_id=uuid4(), experiment=artifact)


@app.get(
    "/api/v1/experiments/{experiment_id}",
    response_model=ExperimentResponse,
    summary="Retrieve a previously executed experiment artifact by UUID",
)
async def get_experiment(
    experiment_id: UUID,
    service: Annotated[EpisodeService, Depends(get_episode_service)],
) -> ExperimentResponse:
    """Read a saved ExperimentArtifact by its strictly validated UUID."""
    artifact = await asyncio.to_thread(service.get_experiment, experiment_id)
    if artifact is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Experiment '{experiment_id}' not found.",
        )

    return ExperimentResponse(
        schema_version="1.0",
        request_id=uuid4(),
        experiment=artifact,
    )


@app.get("/api/v1/experiments/{experiment_id}/progress", response_model=ExperimentProgressResponse)
async def get_experiment_progress(
    experiment_id: UUID,
    service: Annotated[EpisodeService, Depends(get_episode_service)],
) -> ExperimentProgressResponse:
    """Read saved progress without resuming a model or tool."""
    try:
        return await asyncio.to_thread(service.experiment_progress, experiment_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Experiment plan not found.") from exc
    except (OSError, ValueError) as exc:
        raise HTTPException(
            status_code=409, detail="Experiment plan is invalid or unavailable."
        ) from exc
