"""Local Fog Harbor jobs and their confirmed progress."""

import asyncio
import json
import os
from pathlib import Path
from threading import Lock
from time import sleep
from typing import Any, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, BackgroundTasks, HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from packages.application.trace import write_text_atomically
from packages.domain.models import Message, ModelConfig, TokenUsage, ToolCall, ToolSchema
from packages.domain.ports import ModelProviderError
from packages.environments.harbor import (
    DIALOGUE_STYLE,
    NAMES,
    RULES,
    Intent,
    Voyage,
    example_intents,
    moves,
)
from packages.providers.deepseek import (
    DEEPSEEK_MODEL,
    DeepSeekModelProvider,
    configured_deepseek_model,
)

router = APIRouter(prefix="/api/v1/harbor/runs")
_process = uuid4()
_start_lock = Lock()
_active_deepseek: UUID | None = None
REQUEST_LIMIT = 27
OUTPUT_LIMIT = 360
REQUEST_TIMEOUT_SECONDS = 35
_template = Path(__file__).resolve().parents[2] / "docs" / "design" / "fog-harbor.html"

Status = Literal["queued", "running", "completed", "failed", "interrupted"]
Mode = Literal["offline", "deepseek"]


class HarborStart(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start_id: UUID
    mode: Mode


class HarborUsage(BaseModel):
    started: int = 0
    reported: int = 0
    input: int = 0
    output: int = 0
    in_flight: bool = False


class HarborSnapshot(BaseModel):
    id: UUID
    owner: UUID
    mode: Mode = "offline"
    status: Status = "queued"
    frames: list[dict[str, Any]] = Field(default_factory=list)
    usage: HarborUsage = Field(default_factory=HarborUsage)
    error_code: str | None = None


class HarborProgress(BaseModel):
    id: UUID
    mode: Mode = "offline"
    status: Status
    confirmed_shifts: int
    last_notices: list[str]
    usage: HarborUsage | None = None
    error_code: str | None = None


class HarborCapabilities(BaseModel):
    deepseek_ready: bool
    model: str = DEEPSEEK_MODEL
    max_requests: int = REQUEST_LIMIT
    max_output_per_request: int = OUTPUT_LIMIT
    request_timeout_seconds: int = REQUEST_TIMEOUT_SECONDS


class HarborPublicAction(BaseModel):
    name: str
    move: str
    say: str
    effect: str


class HarborPublicShift(BaseModel):
    events: list[HarborPublicAction]
    notices: list[str]
    route: bool
    ship: int
    cargo: list[str]
    ships: list[bool]


class HarborProgressView(HarborProgress):
    public_frames: list[HarborPublicShift]


class HarborOpenRuns(BaseModel):
    runs: list[HarborProgress]
    unreadable_count: int


def _directory() -> Path:
    path = os.environ.get("AGENTLABYRINTH_HARBOR_REPLAYS")
    if not path:
        raise HTTPException(503, "Fog Harbor preview is disabled")
    directory = Path(path).resolve()
    if not directory.is_dir():
        raise HTTPException(503, "Fog Harbor replay directory is unavailable")
    return directory


def _checkpoint(directory: Path, run_id: UUID) -> Path:
    return directory / "progress" / f"{run_id}.json"


def _save(directory: Path, state: HarborSnapshot) -> None:
    write_text_atomically(_checkpoint(directory, state.id), state.model_dump_json())


def _load(directory: Path, run_id: UUID) -> HarborSnapshot:
    try:
        state = HarborSnapshot.model_validate_json(_checkpoint(directory, run_id).read_bytes())
        if (
            state.id != run_id
            or len(state.frames) > 9
            or any(
                not isinstance(frame.get("notices"), list)
                or not all(isinstance(notice, str) for notice in frame["notices"])
                for frame in state.frames
            )
        ):
            raise ValueError("Invalid saved harbor state")
        return state
    except FileNotFoundError as exc:
        raise HTTPException(404, "Fog Harbor run not found") from exc
    except (OSError, ValidationError, ValueError) as exc:
        raise HTTPException(500, "Fog Harbor progress unavailable") from exc


def _progress(directory: Path, state: HarborSnapshot) -> HarborProgress:
    status = state.status
    archived = len(state.frames) == 9 and all(
        (directory / f"run-{state.id}.{extension}").is_file() for extension in ("json", "html")
    )
    if archived:
        status = "completed"
    elif status == "completed":
        status = "failed"
    elif status in ("queued", "running") and state.owner != _process:
        status = "interrupted"
    return HarborProgress(
        id=state.id,
        mode=state.mode,
        status=status,
        confirmed_shifts=len(state.frames),
        last_notices=state.frames[-1]["notices"] if state.frames else [],
        usage=state.usage if state.mode == "deepseek" else None,
        error_code=state.error_code,
    )


def _publish(
    directory: Path,
    state: HarborSnapshot,
    voyage: Voyage,
    template: str,
    model: str = DEEPSEEK_MODEL,
) -> None:
    run_id = state.id
    real = state.mode == "deepseek"
    replay = {
        "source": "DeepSeek 真实回放" if real else "本机离线演练",
        "model": model if real else "",
        "harbor3d": True,
        "usage": state.usage.model_dump() if real else [],
        **voyage.replay(),
    }
    data = json.dumps(replay, ensure_ascii=False).replace("<", r"\u003c")
    shipments = []
    for i, (window, night) in enumerate(((4, 2), (8, 5))):
        frame = voyage.frames[window]
        shipments.append(
            {
                "delivered": voyage.ships[i],
                "routeOpen": frame["route"],
                "cargoCount": len(frame["cargo"]),
                "guards": sum(event["move"] == "值守" for event in voyage.frames[night]["events"]),
                "guardStage": night + 1,
                "shipStage": window + 1,
            }
        )
    summary = {
        "id": str(run_id),
        "model": model if real else "离线演练",
        "teamCoins": sum(voyage.cash),
        "usage": {
            "requests": state.usage.started,
            "input": state.usage.input,
            "output": state.usage.output,
        }
        if real
        else None,
        "shipments": shipments,
    }
    write_text_atomically(directory / f"run-{run_id}.html", template.replace("<!--REPLAY-->", data))
    write_text_atomically(directory / f"run-{run_id}.json", json.dumps(summary, ensure_ascii=False))


def _restore_voyage(state: HarborSnapshot) -> Voyage:
    voyage = Voyage()
    for shift, intent in zip(range(len(state.frames)), example_intents(), strict=False):
        voyage.settle(shift, intent)
    if voyage.frames != state.frames:
        raise ValueError("Saved shifts differ from the fixed offline scenario")
    return voyage


def _execute(directory: Path, run_id: UUID, voyage: Voyage | None = None) -> None:
    state = _load(directory, run_id)
    state.status = "running"
    try:
        template = _template.read_text(encoding="utf-8")
        if template.count("<!--REPLAY-->") != 1:
            raise ValueError("Invalid harbor replay template")
        if voyage is None:
            voyage = _restore_voyage(state)
        confirmed = len(state.frames)
        for shift, intent in enumerate(example_intents()):
            if shift < confirmed:
                continue
            sleep(0.45)
            voyage.settle(shift, intent)
            snapshot = state.model_copy(update={"frames": voyage.frames.copy()})
            _save(directory, snapshot)
            state = snapshot
        _publish(directory, state, voyage, template)
    except Exception:
        state.status = "failed"
        _save(directory, state)
    else:
        state.status = "completed"
        _save(directory, state)


def _deepseek_ready() -> bool:
    return (
        os.getenv("AGENTLABYRINTH_HARBOR_REAL") == "1" and configured_deepseek_model() is not None
    )


def _report_usage(state: HarborSnapshot, usage: TokenUsage | None) -> None:
    state.usage.in_flight = False
    if usage is not None:
        state.usage.reported += 1
        state.usage.input += usage.prompt_tokens
        state.usage.output += usage.completion_tokens


async def _execute_deepseek(directory: Path, run_id: UUID) -> None:
    global _active_deepseek
    try:
        state = await asyncio.to_thread(_load, directory, run_id)
        state.status = "running"
        try:
            template = await asyncio.to_thread(_template.read_text, encoding="utf-8")
            if template.count("<!--REPLAY-->") != 1:
                raise ValueError("Invalid harbor replay template")
            provider = DeepSeekModelProvider(
                single_action_json=True, timeout=REQUEST_TIMEOUT_SECONDS
            )
            config = ModelConfig(
                schema_version="1.1",
                tool_call_mode="single",
                provider="deepseek",
                model=configured_deepseek_model() or DEEPSEEK_MODEL,
                temperature=0,
                max_tokens=OUTPUT_LIMIT,
            )
            voyage = Voyage()
            for shift in range(9):
                actions = moves(shift)
                parameters = Intent.model_json_schema()
                parameters["properties"]["move"]["enum"] = actions
                tool = ToolSchema(
                    name="take_shift",
                    description="提交一个工位动作和一句公开广播",
                    version="1",
                    risk_level="LOW_RISK_WRITE",
                    parameters=parameters,
                )
                intents = {}
                for actor, name in enumerate(NAMES):
                    messages = [
                        Message(role="system", content={"rules": RULES + DIALOGUE_STYLE}),
                        Message(role="user", content=voyage.observation(actor)),
                    ]
                    if state.usage.started >= REQUEST_LIMIT:
                        raise ValueError("Fog Harbor request limit exceeded")
                    state.usage.started += 1
                    state.usage.in_flight = True
                    await asyncio.to_thread(_save, directory, state)
                    try:
                        result = await provider.generate(messages, [tool], config)
                    except ModelProviderError as exc:
                        _report_usage(state, exc.token_usage)
                        state.error_code = exc.code
                        raise
                    _report_usage(state, result.token_usage)
                    await asyncio.to_thread(_save, directory, state)
                    if not isinstance(result.action, ToolCall) or result.action.name != tool.name:
                        state.error_code = "INVALID_MODEL_RESPONSE"
                        raise ValueError("Invalid harbor action")
                    if result.token_usage is None:
                        state.error_code = "MISSING_TOKEN_USAGE"
                        raise ValueError("Missing usage")
                    try:
                        intent = Intent.model_validate(result.action.arguments)
                    except ValidationError:
                        state.error_code = "INVALID_MODEL_RESPONSE"
                        raise
                    if intent.move not in actions:
                        state.error_code = "INVALID_MODEL_RESPONSE"
                        raise ValueError("Invalid move for this shift")
                    intents[name] = intent.model_dump(mode="json")
                voyage.settle(shift, intents)
                snapshot = state.model_copy(update={"frames": voyage.frames.copy()})
                await asyncio.to_thread(_save, directory, snapshot)
                state = snapshot
            await asyncio.to_thread(_publish, directory, state, voyage, template, config.model)
        except Exception:
            state.status = "failed"
            state.error_code = state.error_code or "HARBOR_RUN_FAILED"
        else:
            state.status = "completed"
        await asyncio.to_thread(_save, directory, state)
    finally:
        with _start_lock:
            if _active_deepseek == run_id:
                _active_deepseek = None


@router.get("/capabilities", response_model=HarborCapabilities)
def harbor_capabilities() -> HarborCapabilities:
    _directory()
    return HarborCapabilities(
        deepseek_ready=_deepseek_ready(), model=configured_deepseek_model() or DEEPSEEK_MODEL
    )


@router.post("", status_code=202, response_model=HarborProgress)
def start_harbor_run(body: HarborStart, background_tasks: BackgroundTasks) -> HarborProgress:
    global _active_deepseek
    directory = _directory()
    with _start_lock:
        if _checkpoint(directory, body.start_id).exists():
            known = _load(directory, body.start_id)
            if known.mode != body.mode:
                raise HTTPException(409, "Fog Harbor start ID belongs to another mode")
            return _progress(directory, known)
        if body.mode == "deepseek":
            if not _deepseek_ready():
                raise HTTPException(503, "DeepSeek is not configured for Fog Harbor")
            if _active_deepseek is not None:
                raise HTTPException(409, "Another Fog Harbor DeepSeek run is active")
        # Internal replay filenames share the same UUID namespace as previously imported runs.
        if any((directory / f"run-{body.start_id}.{ext}").exists() for ext in ("json", "html")):
            raise HTTPException(409, "Fog Harbor run ID already exists")
        state = HarborSnapshot(id=body.start_id, owner=_process, mode=body.mode)
        _save(directory, state)
        if state.mode == "deepseek":
            _active_deepseek = state.id
            background_tasks.add_task(_execute_deepseek, directory, state.id)
        else:
            background_tasks.add_task(_execute, directory, state.id)
        return _progress(directory, state)


@router.get("", response_model=HarborOpenRuns)
def list_harbor_open_runs() -> HarborOpenRuns:
    directory = _directory()
    runs = []
    unreadable = 0
    for path in sorted((directory / "progress").glob("*.json")):
        try:
            run_id = UUID(path.stem)
            if str(run_id) != path.stem:
                raise ValueError("Invalid harbor checkpoint filename")
            progress = _progress(directory, _load(directory, run_id))
        except (HTTPException, ValueError):
            unreadable += 1
            continue
        if progress.status != "completed":
            runs.append(progress)
    return HarborOpenRuns(runs=runs, unreadable_count=unreadable)


@router.post("/{run_id}/resume", status_code=202, response_model=HarborProgress)
def resume_harbor_run(run_id: UUID, background_tasks: BackgroundTasks) -> HarborProgress:
    directory = _directory()
    with _start_lock:
        state = _load(directory, run_id)
        progress = _progress(directory, state)
        if progress.status not in ("failed", "interrupted"):
            return progress
        if state.mode == "deepseek":
            raise HTTPException(409, "DeepSeek runs cannot be resumed")
        try:
            voyage = _restore_voyage(state)
        except ValueError as exc:
            raise HTTPException(409, "Saved shifts could not be verified") from exc
        state.owner, state.status = _process, "queued"
        _save(directory, state)
        background_tasks.add_task(_execute, directory, run_id, voyage)
        return _progress(directory, state)


@router.get("/{run_id}", response_model=HarborProgressView)
def read_harbor_run(run_id: UUID) -> HarborProgressView:
    directory = _directory()
    state = _load(directory, run_id)
    try:
        frames = [HarborPublicShift.model_validate(frame) for frame in state.frames]
    except ValidationError as exc:
        raise HTTPException(500, "Fog Harbor public shift unavailable") from exc
    return HarborProgressView(**_progress(directory, state).model_dump(), public_frames=frames)
