"""Exercise the HTTP guard at the ASGI boundary, including a real SSE disconnect."""

import asyncio
import json
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from starlette.types import Message, Receive, Scope, Send

from apps.api import main
from apps.api.service import EpisodeService
from packages.domain.models import Message as ModelMessage
from packages.domain.models import ModelConfig, ModelResponse, ToolSchema
from packages.environments.gridworld.environment import TASK_NAME
from packages.providers.gridworld_fake import GridWorldFakeProvider


@pytest.mark.parametrize("lab", [False, True])
def test_disconnect_after_first_trace_preserves_one_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lab: bool
) -> None:
    monkeypatch.setenv("AGENTLABYRINTH_WORKER_LAB", "1" if lab else "0")
    service = EpisodeService(artifacts_dir=tmp_path, database_path=tmp_path / "lab.sqlite3")
    monkeypatch.setitem(main.app.dependency_overrides, main.get_episode_service, lambda: service)
    generate = GridWorldFakeProvider.generate

    async def check() -> None:
        release = asyncio.Event()
        delivered = asyncio.Event()
        calls = 0

        async def paused(
            self: GridWorldFakeProvider,
            messages: list[ModelMessage],
            tools: list[ToolSchema],
            config: ModelConfig,
        ) -> ModelResponse:
            nonlocal calls
            calls += 1
            await release.wait()
            return await generate(self, messages, tools, config)

        monkeypatch.setattr(GridWorldFakeProvider, "generate", paused)
        scope: Scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "method": "POST",
            "path": "/api/v1/episodes/stream",
            "query_string": b"",
            "headers": [
                (b"content-type", b"application/json"),
                (b"origin", b"http://localhost:4173"),
            ],
        }
        payload = json.dumps(
            dict(
                request_id=str(uuid4()),
                schema_version="1.3",
                suite="gridworld",
                task_id=TASK_NAME,
                provider="fake",
                model="fake-model",
                scenario="success",
            )
        ).encode()
        sent: list[Message] = []
        requested = False

        async def receive() -> Message:
            nonlocal requested
            if not requested:
                requested = True
                return {"type": "http.request", "body": payload}
            await delivered.wait()
            return {"type": "http.disconnect"}

        async def send(message: Message) -> None:
            sent.append(message)
            if message.get("body", b"").startswith(b"event: trace"):
                delivered.set()

        existing = main._stream_runs.copy()
        try:
            async with asyncio.timeout(10):
                await main.app(scope, receive, send)
            assert delivered.is_set() and sent[0]["status"] == 200
            headers = dict(sent[0]["headers"])
            assert headers[b"access-control-allow-origin"] == b"http://localhost:4173"
            assert (b"x-worker-lab" in headers) == lab
            assert not any(b"event: complete" in msg.get("body", b"") for msg in sent)
            assert len(main._stream_runs - existing) == 1
        finally:
            release.set()
            async with asyncio.timeout(10):
                await asyncio.gather(*(main._stream_runs - existing))
        assert main._stream_runs == existing
        first = json.loads(sent[1]["body"].split(b"data: ", 1)[1])
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://lab"
        ) as client:
            response = await client.get(f"/api/v1/episodes/{first['episode_id']}")
        saved = response.json()["artifact"]
        assert saved["evaluation"]["success"]
        assert saved["events"][0]["event_id"] == first["event_id"]
        assert calls == saved["episode"]["model_call_count"] == 8

    try:
        asyncio.run(check())
    finally:
        assert service._sqlite_store
        service._sqlite_store.engine.dispose()


@pytest.mark.parametrize("queued,pg", [(False, True), (True, False), (True, True)])
def test_lab_headers_and_post_restrictions(
    monkeypatch: pytest.MonkeyPatch, queued: bool, pg: bool
) -> None:
    monkeypatch.setenv("AGENTLABYRINTH_WORKER_LAB", "1")
    monkeypatch.setenv("AGENTLABYRINTH_PG_DISPATCH", "1" if pg else "0")

    async def with_lifespan_state(scope: Scope, receive: Receive, send: Send) -> None:
        if queued:
            scope.setdefault("state", {})["gridworld_queue"] = object()
        await main.app(scope, receive, send)

    async def check() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=with_lifespan_state),
            base_url="http://lab",
        ) as client:
            assert (await client.post("/api/v1/episodes")).status_code == 403
            response = await client.get("/openapi.json")
            assert response.status_code == 200
            assert response.headers["x-worker-lab"] == ("queue" if queued else "api")
            assert response.headers.get("x-tutorial-reconnect") == ("1" if queued and pg else None)

    asyncio.run(check())
