"""ADR-065: private, bounded execution of the offline GridWorld tutorial."""

import asyncio
import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from uuid import UUID

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse

from apps.api.episode_lock import initialization_lock
from apps.api.schemas import CreateEpisodeRequest
from apps.api.service import DEFAULT_ARTIFACTS_DIR, EpisodeService
from packages.domain.models import EpisodeArtifact, TraceEvent
from packages.environments.gridworld.environment import TASK_NAME


def lab_service() -> EpisodeService:
    folder = DEFAULT_ARTIFACTS_DIR / "worker-lab"
    if os.environ.get("AGENTLABYRINTH_LAB_POSTGRES") == "1":
        from packages.infrastructure.postgres_episode_store import PostgresEpisodeStore

        return EpisodeService(artifacts_dir=folder, episode_store=PostgresEpisodeStore())
    with initialization_lock(folder / "runs.init.lock"):
        return EpisodeService(artifacts_dir=folder, database_path=folder / "runs.sqlite3")


def eligible(req: CreateEpisodeRequest) -> bool:
    return (
        req.suite == "gridworld"
        and req.task_id == TASK_NAME
        and req.provider == "fake"
        and req.model == "fake-model"
        and req.tool_transport == "local"
        and req.scenario in (None, "success")
    )


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    service = lab_service()
    app.state.service = service
    app.state.slots = asyncio.Semaphore(16)
    app.state.execution = asyncio.Lock()
    app.state.active = set()
    try:
        yield
    finally:
        await asyncio.gather(*app.state.active, return_exceptions=True)
        from packages.infrastructure.sqlite_episode_store import RelationalEpisodeStore

        if isinstance(service._episode_store, RelationalEpisodeStore):
            service._episode_store.engine.dispose()


app = FastAPI(lifespan=lifespan, openapi_url=None)


@app.get("/health")
def health() -> dict[str, bool]:
    return {"ready": True}


@app.post("/internal/v1/tutorial")
async def execute(req: CreateEpisodeRequest, request: Request) -> StreamingResponse:
    if (
        not eligible(req)
        or "origin" in request.headers
        or request.headers.get("x-lab-worker") != "1"
    ):
        raise HTTPException(403, "Only the offline tutorial is allowed")
    state = request.app.state
    slots: asyncio.Semaphore = state.slots
    if slots.locked():
        raise HTTPException(503, "Worker full")
    await slots.acquire()
    loop = asyncio.get_running_loop()
    messages: asyncio.Queue[str | None] = asyncio.Queue()
    service: EpisodeService = state.service

    def publish(event: TraceEvent) -> None:
        loop.call_soon_threadsafe(messages.put_nowait, event.model_dump_json())

    def play() -> UUID:
        result = asyncio.run(service.execute_episode(req, on_event=publish))
        return result.episode.episode_id

    async def run() -> None:
        try:
            # One running episode per process. The HTTP loop can flush events during saves.
            async with state.execution:
                episode_id = await asyncio.to_thread(play)
            messages.put_nowait(f"saved {episode_id}")
        except Exception:
            messages.put_nowait("failed")
        finally:
            slots.release()
            messages.put_nowait(None)

    task = asyncio.create_task(run())
    state.active.add(task)
    task.add_done_callback(state.active.discard)

    async def lines() -> AsyncIterator[str]:
        while (message := await messages.get()) is not None:
            yield message + "\n"

    return StreamingResponse(
        lines(), media_type="text/plain", headers={"X-Request-ID": str(req.request_id)}
    )


async def relay(
    client: httpx.AsyncClient,
    service: EpisodeService,
    req: CreateEpisodeRequest,
    publish: Callable[[TraceEvent], None],
) -> EpisodeArtifact:
    """Never retry an ambiguous POST. Only the shared, validated artifact can finish the SSE."""
    seen: list[TraceEvent] = []
    async with client.stream(
        "POST",
        "/internal/v1/tutorial",
        json=req.model_dump(mode="json"),
        headers={"X-Lab-Worker": "1"},
    ) as response:
        response.raise_for_status()
        if response.headers.get("X-Request-ID") != str(req.request_id):
            raise RuntimeError("Worker request mismatch")
        async for line in response.aiter_lines():
            if line.startswith("saved "):
                if not seen or line != f"saved {seen[0].episode_id}":
                    raise RuntimeError("Worker completion mismatch")
                saved = await asyncio.to_thread(service.get_episode, seen[0].episode_id)
                if saved is None or list(saved.events) != seen:
                    raise RuntimeError("Worker trace mismatch")
                return saved
            if line == "failed":
                raise RuntimeError("Worker execution failed")
            event = TraceEvent.model_validate_json(line)
            if (not seen and event.event_type != "EPISODE_STARTED") or (
                seen and event.episode_id != seen[0].episode_id
            ):
                raise RuntimeError("Worker episode mismatch")
            seen.append(event)
            publish(event)
    raise RuntimeError("Worker closed before confirming storage")
