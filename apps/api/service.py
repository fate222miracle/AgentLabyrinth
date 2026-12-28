"""Application service for running and retrieving ToolLab episodes and experiments."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections.abc import Callable
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic, time_ns
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID, uuid4, uuid5

from apps.api.cooperative import CooperativeComparisons
from apps.api.episode_lock import claim_episode, episode_is_active
from apps.api.gridworld_batch import MODELS, BatchList, BatchPlan, BatchResult, BatchRun, BatchView
from apps.api.interactive import InteractiveEpisodes
from apps.api.schemas import (
    ALLOWED_FAKE_SCENARIOS,
    GRIDWORLD_ALLOWED_MODEL_IDS,
    CatalogIssue,
    CreateEpisodeRequest,
    CreateEpisodeReviewRequest,
    CreateExperimentRequest,
    CreateGridWorldReviewRequest,
    ExperimentDashboardItem,
    ExperimentDashboardResponse,
    ExperimentJobState,
    ExperimentProgressArm,
    ExperimentProgressResponse,
    FaultProfile,
    GridWorldComparisonResponse,
    GridWorldComparisonRow,
    GridWorldExecutionView,
    GridWorldRealExecutionView,
    GridWorldReviewListResponse,
    MetaResponse,
    ModelOption,
    TaskOption,
    is_model_permitted,
)
from packages.application.checkpoint import (
    CheckpointStore,
    EpisodeCheckpoint,
    EpisodeStore,
    read_completed_episode,
    resume_checkpointed_episode,
    run_checkpointed_episode,
)
from packages.application.experiment import (
    ExperimentArtifact,
    ExperimentCheckpoint,
    compute_config_hash,
    create_experiment_plan,
    experiment_checkpoint_path,
    read_experiment,
    read_experiment_checkpoint,
    run_experiment,
    write_experiment_checkpoint,
)
from packages.application.gridworld_review import (
    PairReview,
    build_pair_input,
    comparison_key,
    complete_usage,
    judge_pair,
    ordered_pair,
    planned_comparison_key,
    verify_citations,
)
from packages.application.reference_pricing import reference_price_version
from packages.application.regression import fixed_config
from packages.application.review import (
    EpisodeReviewArtifact,
    build_review_input,
    create_human_review,
    create_judge_review,
    read_review,
    write_review,
)
from packages.application.trace import content_hash, read_artifact, write_text_atomically
from packages.domain.models import (
    DEEPSEEK_MODEL_IDS,
    GRIDWORLD_ACTION_PROMPT_VERSION,
    GRIDWORLD_GALLERY_ACTION_PROMPT_VERSION,
    JDCLOUD_MODELS,
    AgentSpec,
    Budget,
    ContextPolicy,
    EpisodeArtifact,
    EstimatedCost,
    FinalAnswer,
    ModelConfig,
    ModelResponse,
    PlanningConfig,
    ReflectionConfig,
    RunConfig,
    RuntimeBackend,
    TaskSpec,
    TokenUsage,
    ToolCallMode,
    TraceEvent,
)
from packages.domain.ports import (
    Environment,
    Evaluator,
    ModelProvider,
    ModelProviderError,
    ToolValidator,
)
from packages.environments.bfcl.adapter import ROOT as BFCL_ROOT
from packages.environments.bfcl.adapter import BFCLAdapter
from packages.environments.bfcl.environment import BFCLEnvironment
from packages.environments.gridworld.environment import (
    ENVIRONMENT_VERSION as GRIDWORLD_ENVIRONMENT_VERSION,
)
from packages.environments.gridworld.environment import (
    GALLERY_REAL_MAX_ACTIONS as GRIDWORLD_GALLERY_REAL_MAX_ACTIONS,
)
from packages.environments.gridworld.environment import (
    GALLERY_REAL_MAX_TIME_MS as GRIDWORLD_GALLERY_REAL_MAX_TIME_MS,
)
from packages.environments.gridworld.environment import (
    GALLERY_REAL_PROFILE as GRIDWORLD_GALLERY_REAL_PROFILE,
)
from packages.environments.gridworld.environment import (
    GALLERY_REAL_ROUTE_HINTS as GRIDWORLD_GALLERY_REAL_ROUTE_HINTS,
)
from packages.environments.gridworld.environment import (
    GALLERY_TASK_NAME as GRIDWORLD_GALLERY_TASK_NAME,
)
from packages.environments.gridworld.environment import (
    MAX_ACTIONS as GRIDWORLD_MAX_ACTIONS,
)
from packages.environments.gridworld.environment import (
    REAL_BUDGET_PROFILE as GRIDWORLD_REAL_BUDGET_PROFILE,
)
from packages.environments.gridworld.environment import (
    REAL_MAX_OUTPUT_TOKENS as GRIDWORLD_REAL_MAX_OUTPUT_TOKENS,
)
from packages.environments.gridworld.environment import (
    REAL_TOKEN_BUDGET as GRIDWORLD_REAL_TOKEN_BUDGET,
)
from packages.environments.gridworld.environment import (
    SOURCE_TOKEN_BUDGET as GRIDWORLD_SOURCE_TOKEN_BUDGET,
)
from packages.environments.gridworld.environment import TASK_NAME as GRIDWORLD_TUTORIAL_TASK_NAME
from packages.environments.gridworld.environment import (
    GridWorldEnvironment,
)
from packages.environments.gridworld.evaluator import GridWorldKeyDoorEvaluator
from packages.environments.gridworld.mcp_environment import MCPGridWorldEnvironment
from packages.environments.tool_lab.environment import (
    TOOL_LAB_TOOL_SET_VERSION,
    TOOL_LAB_TOOL_SET_VERSIONS,
    ToolLabEnvironment,
    create_tool_lab_registry,
)
from packages.environments.tool_lab.interactive import TASK as APPROVAL_TASK
from packages.environments.tool_lab.mcp import MCP_DISCONNECTED_URL, MCPToolLabEnvironment
from packages.evaluation.bfcl import BFCLEvaluator
from packages.evaluation.order_status import OrderStatusEvaluator
from packages.providers.aihubmix import AIHubMixModelProvider, list_available_model_ids
from packages.providers.deepseek import DeepSeekModelProvider, configured_deepseek_model
from packages.providers.fake import FakeModelProvider
from packages.providers.gridworld_fake import GridWorldFakeProvider
from packages.providers.jdcloud import JDCloudModelProvider, jdcloud_enabled
from packages.runtime.factory import create_runtime, runtime_version
from packages.tools.executor import ToolExecutor
from packages.tools.registry import DefaultToolValidator

if TYPE_CHECKING:
    from packages.infrastructure.sqlite_episode_store import SQLiteEpisodeStore

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_ARTIFACTS_DIR = ROOT / "artifacts"
DEFAULT_TASKS_DIR = ROOT / "benchmarks/tool_lab_core/tasks"
DEFAULT_MODELS_PATH = ROOT / "benchmarks/tool_lab_core/models.json"
DEFAULT_AIHUBMIX_AGENT = ROOT / "benchmarks/tool_lab_core/agents/aihubmix-m1.json"
DEFAULT_FAKE_AGENT = ROOT / "benchmarks/tool_lab_core/agents/baseline-m0.json"
DEFAULT_RECOVERY_AGENT = ROOT / "benchmarks/tool_lab_core/agents/recovery-m1.json"
DEFAULT_GRIDWORLD_TASKS_DIR = ROOT / "benchmarks/gridworld/tasks"


class ExperimentJobStopped(Exception):
    """A user requested a stop at an Experiment Episode boundary."""

    def __init__(self, action: str) -> None:
        self.action = action
        super().__init__(action)


def _backend_revision(backend: RuntimeBackend) -> str:
    """PydanticAI joined the additive Agent revision; older backends keep the legacy one."""
    return "1.4" if backend == "pydantic_ai" else "1.1"


def _recovery_backend(config: dict[str, Any]) -> RuntimeBackend | None:
    """Report the saved right-side backend so charts never mislabel a third Runtime."""
    recovery = config.get("recovery_agent")
    backend = recovery.get("runtime_backend") if isinstance(recovery, dict) else None
    return backend if backend in ("handwritten", "langgraph", "pydantic_ai") else None


class EpisodeService:
    """Coordinates execution, persistence, and retrieval of episodes and experiments."""

    def __init__(
        self,
        artifacts_dir: Path | None = None,
        tasks_dir: Path | None = None,
        models_path: Path | None = None,
        live_model_catalog: bool = False,
        tool_set_version: str = TOOL_LAB_TOOL_SET_VERSION,
        database_path: Path | None = None,
        episode_store: EpisodeStore | None = None,
    ) -> None:
        if database_path is not None and episode_store is not None:
            raise ValueError("Choose one Episode store")
        if tool_set_version not in TOOL_LAB_TOOL_SET_VERSIONS:
            raise ValueError("Unsupported ToolLab tool description version")
        self.tool_set_version = tool_set_version
        self.artifacts_dir = artifacts_dir or DEFAULT_ARTIFACTS_DIR
        self.tasks_dir = tasks_dir or DEFAULT_TASKS_DIR
        self.models_path = models_path or DEFAULT_MODELS_PATH
        self._mcp_locks = self.artifacts_dir / "checkpoints" / ".locks"
        self.live_model_catalog = live_model_catalog
        self._sqlite_store: SQLiteEpisodeStore | None = None
        self.cooperative: CooperativeComparisons | None = None
        if database_path is not None:
            from packages.infrastructure.cooperative_store import CooperativeComparisonStore
            from packages.infrastructure.sqlite_episode_store import SQLiteEpisodeStore as Store

            self._sqlite_store = Store(database_path)
            db = database_path.resolve()
            self._mcp_locks = db.with_name(db.name + ".locks")
            self.cooperative = CooperativeComparisons(
                CooperativeComparisonStore(self._sqlite_store.engine), self.artifacts_dir
            )
        self._episode_store: EpisodeStore = (
            episode_store
            or self._sqlite_store
            or CheckpointStore(self.artifacts_dir / "checkpoints")
        )
        self.interactive = InteractiveEpisodes(self._episode_store, self.artifacts_dir)
        self._live_model_ids: set[str] = set()
        self._model_catalog_expires_at = 0.0
        self._model_catalog_status = "static"
        self._model_catalog_lock = threading.Lock()
        self.bfcl = BFCLAdapter()
        self.bfcl_java = BFCLAdapter(
            BFCL_ROOT / "benchmarks/bfcl_java_adapted/dataset_manifest.json",
            BFCL_ROOT / ".cache/bfcl/java_subset.json",
        )
        self._started_ns = time_ns()
        self._resuming: set[UUID] = set()
        self._gridworld_batch: asyncio.Task[None] | None = None
        self._gridworld_batch_id: UUID | None = None
        self._comparison_rows: dict[UUID, tuple[str, GridWorldComparisonRow]] = {}
        self._gridworld_batch_lock = asyncio.Lock()
        # Windows can reject replacement while a progress reader holds the manifest open.
        self._batch_manifest_lock = threading.Lock()
        self._resuming_experiments: set[UUID] = set()

    def _job_path(self, experiment_id: UUID) -> Path:
        return self.artifacts_dir / "experiments" / "jobs" / f"{experiment_id}.json"

    def _load_experiment_plan(self, experiment_id: UUID) -> ExperimentCheckpoint | None:
        stored = (
            self._sqlite_store.load_experiment_plan(experiment_id)
            if self._sqlite_store is not None
            else None
        )
        path = experiment_checkpoint_path(self.artifacts_dir, experiment_id)
        legacy = read_experiment_checkpoint(path) if path.is_file() else None
        if stored is not None and legacy is not None and stored != legacy:
            raise ValueError("Experiment plan storage sources conflict")
        return stored or legacy

    def _save_experiment_plan(self, plan: ExperimentCheckpoint) -> None:
        if self._sqlite_store is not None:
            if experiment_checkpoint_path(self.artifacts_dir, plan.experiment_id).exists():
                raise ValueError("Experiment plan storage sources conflict")
            self._sqlite_store.save_experiment_plan(plan)
        else:
            write_experiment_checkpoint(
                experiment_checkpoint_path(self.artifacts_dir, plan.experiment_id), plan
            )

    def get_experiment_plan(self, experiment_id: UUID) -> ExperimentCheckpoint | None:
        """Read a frozen plan without executing or repairing it."""
        return self._load_experiment_plan(experiment_id)

    def get_experiment_job(self, experiment_id: UUID) -> ExperimentJobState | None:
        """Read a saved job without executing an Experiment."""
        path = self._job_path(experiment_id)
        stored = (
            self._sqlite_store.load_experiment_job(experiment_id)
            if self._sqlite_store is not None
            else None
        )
        legacy = path.read_text(encoding="utf-8") if path.is_file() else None
        if stored is not None and legacy is not None:
            if ExperimentJobState.model_validate_json(
                stored
            ) != ExperimentJobState.model_validate_json(legacy):
                raise ValueError("Experiment job storage sources conflict")
        payload = stored or legacy
        if payload is None:
            return None
        state = ExperimentJobState.model_validate_json(payload)
        if state.experiment_id != experiment_id:
            raise ValueError("Experiment job ID mismatch")
        return state

    def resumable_experiment_job_ids(self) -> list[UUID]:
        """Find stopped local jobs with a valid saved plan and no complete result."""
        result: list[UUID] = []
        ids = {
            UUID(path.stem) for path in (self.artifacts_dir / "experiments" / "jobs").glob("*.json")
        }
        if self._sqlite_store is not None:
            ids.update(self._sqlite_store.experiment_job_ids())
        for experiment_id in ids:
            try:
                state = self.get_experiment_job(experiment_id)
                if state is None or state.status in {"completed", "cancelled", "failed"}:
                    continue
                plan = self._load_experiment_plan(experiment_id)
                if plan is None:
                    continue
                if plan.experiment_id != experiment_id:
                    continue
                final = self.get_experiment(experiment_id)
                if final is None:
                    result.append(experiment_id)
            except (OSError, ValueError) as exc:
                raise ValueError("Saved job records are invalid or unavailable") from exc
        return sorted(result)

    def _save_job(self, state: ExperimentJobState) -> ExperimentJobState:
        payload = state.model_dump_json(indent=2) + "\n"
        if self._sqlite_store is not None:
            if self._job_path(state.experiment_id).exists():
                raise ValueError("Experiment job storage sources conflict")
            self._sqlite_store.save_experiment_job(state.experiment_id, payload, create=False)
        else:
            write_text_atomically(self._job_path(state.experiment_id), payload)
        return state

    def reserve_experiment_job(
        self, experiment_id: UUID, plan: ExperimentCheckpoint | None = None
    ) -> ExperimentJobState:
        """Claim a new ID, saving its fixed plan before a Job can be accepted."""
        if (
            self.get_experiment_job(experiment_id) is not None
            or self._load_experiment_plan(experiment_id) is not None
            or self.get_experiment(experiment_id) is not None
        ):
            raise ValueError("Experiment ID already exists")
        if plan is not None:
            plan.verify()
            if plan.experiment_id != experiment_id:
                raise ValueError("Experiment plan ID mismatch")
        state = ExperimentJobState(
            experiment_id=experiment_id,
            status="queued",
            updated_at=datetime.now(UTC).isoformat(),
        )
        if self._sqlite_store is not None and plan is not None:
            self._sqlite_store.reserve_experiment(plan, state.model_dump_json(indent=2) + "\n")
            return state
        if plan is not None:
            self._save_experiment_plan(plan)
        if self._sqlite_store is not None:
            self._sqlite_store.save_experiment_job(
                experiment_id, state.model_dump_json(indent=2) + "\n", create=True
            )
            return state
        return self._save_job(state)

    def update_experiment_job(
        self,
        experiment_id: UUID,
        *,
        status: str | None = None,
        requested_action: str | None = None,
        error_code: str | None = None,
    ) -> ExperimentJobState:
        """Persist one local job transition atomically."""
        current = self.get_experiment_job(experiment_id)
        if current is None:
            raise ValueError("Experiment job does not exist")
        data = current.model_dump()
        if status is not None:
            data["status"] = status
        data["requested_action"] = requested_action
        data["error_code"] = error_code
        data["updated_at"] = datetime.now(UTC).isoformat()
        return self._save_job(ExperimentJobState.model_validate(data))

    def request_experiment_action(self, experiment_id: UUID, action: str) -> ExperimentJobState:
        """Request pause or cancel; the runner applies it at its next safe boundary."""
        if action not in {"pause", "cancel"}:
            raise ValueError("Unknown experiment action")
        current = self.get_experiment_job(experiment_id)
        if current is None or current.status not in {"queued", "running", "paused", "interrupted"}:
            raise ValueError("Experiment job cannot be controlled in its current state")
        if current.status in {"paused", "interrupted"}:
            if action != "cancel":
                raise ValueError("Only cancellation is available for a stopped job")
            return self.update_experiment_job(experiment_id, status="cancelled")
        return self.update_experiment_job(
            experiment_id, status=current.status, requested_action=action
        )

    def _check_experiment_action(self, experiment_id: UUID) -> None:
        state = self.get_experiment_job(experiment_id)
        if state is None:
            raise ValueError("Experiment job disappeared")
        if state.requested_action is not None:
            raise ExperimentJobStopped(state.requested_action)

    def _get_live_model_ids(self) -> set[str]:
        """Cache visible IDs; the catalog does not prove invocation permission."""
        if not self.live_model_catalog:
            return set()
        with self._model_catalog_lock:
            now = monotonic()
            if now >= self._model_catalog_expires_at:
                try:
                    self._live_model_ids = list_available_model_ids()
                    self._model_catalog_status = "live"
                    self._model_catalog_expires_at = now + 300
                except Exception as exc:
                    logging.getLogger(__name__).warning(
                        "AIHubMix model catalog unavailable (%s)",
                        exc.code if isinstance(exc, ModelProviderError) else type(exc).__name__,
                    )
                    self._live_model_ids = set()
                    self._model_catalog_status = "unavailable"
                    self._model_catalog_expires_at = now + 30
            return self._live_model_ids

    def _read_model_catalog(self) -> tuple[list[ModelOption], str, set[str], bool]:
        """Use the same validated entries for discovery and model admission."""
        try:
            data = json.loads(self.models_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not isinstance(data.get("models"), list):
                raise ValueError("Invalid catalog")
        except (OSError, ValueError):
            logging.getLogger(__name__).warning("Local model catalog unavailable")
            return [], "coding-minimax-m2.7-free", set(), True

        models: list[ModelOption] = []
        exceptions: set[str] = set()
        for item in data["models"]:
            try:
                model = ModelOption.model_validate(item)
            except ValueError:
                continue
            if (model.id == "fake") != (model.provider == "fake"):
                continue
            if not model.id.strip() or not model.name.strip():
                continue
            models.append(model)
            if model.provider == "aihubmix" and item.get("allow_catalog_missing") is True:
                exceptions.add(model.id)
        incomplete = not models or len(models) != len(data["models"])
        if incomplete:
            logging.getLogger(__name__).warning("Skipped invalid local model entries")
        default = data.get("default_model", "coding-minimax-m2.7-free")
        return models, default if isinstance(default, str) else "fake", exceptions, incomplete

    def _configured_model_ids(self, *, catalog_optional: bool = False) -> set[str]:
        models, _, exceptions, _ = self._read_model_catalog()
        if catalog_optional:
            return exceptions
        return {model.id for model in models if model.provider == "aihubmix"}

    def _get_task(self, task_id: str) -> TaskSpec:
        """Resolve only catalog entries; user input is never used as a path."""
        for task in self._load_all_tasks():
            if task_id in (task.name, str(task.id)):
                return task
        raise ValueError("Task not found in the selected suite")

    @staticmethod
    def _with_token_budget(task: TaskSpec, token_budget: int | None) -> TaskSpec:
        """Record an explicit run override while keeping source tasks unchanged."""
        if token_budget is None:
            return task
        return task.model_copy(
            update={
                "token_budget": token_budget,
                "evaluator_config": {
                    **task.evaluator_config,
                    "source_token_budget": task.token_budget,
                },
            }
        )

    @staticmethod
    def _with_document_search(task: TaskSpec, enabled: bool) -> TaskSpec:
        """Pin a new search contract without rewriting source documents or old tasks."""
        if not enabled or not task.initial_state.get("documents"):
            return task
        return task.model_copy(
            update={
                "version": task.version + ("." if "+" in task.version else "+") + "id-search-v1",
                "constraints": (
                    *task.constraints,
                    "文档搜索先按document_id完全匹配，否则只匹配标题/正文的字面片段，不做翻译或语义检索；"
                    "已读正文中的文档ID可直接阅读，无须重新搜索。",
                ),
                "evaluator_config": {
                    **task.evaluator_config,
                    "document_search_protocol": "id-first-literal-v1",
                    "source_search_task_version": task.version,
                },
            }
        )

    @staticmethod
    def _with_call_mode(task: TaskSpec, mode: ToolCallMode | None) -> TaskSpec:
        """Freeze explicit batch constraints without rewriting source task files."""
        if mode != "serial":
            return task
        constraints = tuple(
            c for c in task.constraints if not c.startswith("每轮只提出一个工具调用")
        )
        return task.model_copy(
            update={
                "version": task.version + ("." if "+" in task.version else "+") + "serial-v1",
                "constraints": (
                    *constraints,
                    "每轮可提出1至8个已知参数的只读工具调用，平台按顺序执行；"
                    "需要前项返回的调用须另起一轮；submit_answer及其他写工具必须单独调用。",
                ),
                "evaluator_config": {
                    **task.evaluator_config,
                    "source_task_version": task.version,
                    "tool_call_protocol": "serial-read-batch-v1",
                },
            }
        )

    @staticmethod
    def _agent_with_call_mode(agent: AgentSpec, mode: ToolCallMode | None) -> AgentSpec:
        """Keep legacy model bytes when no new execution mode was requested."""
        if mode is None:
            return agent
        return agent.model_copy(
            update={
                "model": agent.model.model_copy(
                    update={"schema_version": "1.1", "tool_call_mode": mode}
                )
            }
        )

    @staticmethod
    def _with_fault_profile(task: TaskSpec, profile: FaultProfile) -> TaskSpec:
        """Create an explicit test-only task variant without changing catalog data."""
        if profile == "none":
            return task
        initial_state = {**task.initial_state}
        if profile == "tool_timeout":
            initial_state["timeout_tool"] = (
                "search_documents" if initial_state.get("documents") else "query_records"
            )
        elif profile == "empty_result":
            if initial_state.get("documents"):
                initial_state["document_query"] = "__fault_no_match__"
            else:
                initial_state["target_order_id"] = "ORD-FAULT-NOT-FOUND"
        elif profile == "mcp_disconnect":
            if not initial_state.get("documents"):
                raise ValueError("MCP disconnect requires a document task")
            initial_state["mcp_disconnect"] = True
        return task.model_copy(
            update={
                "initial_state": initial_state,
                "evaluator_config": {**task.evaluator_config, "fault_profile": profile},
            }
        )

    @staticmethod
    def _agent_with_token_budget(agent: AgentSpec, token_budget: int | None) -> AgentSpec:
        """Keep agent and task limits consistent for an explicit override."""
        if token_budget is None:
            return agent
        return agent.model_copy(
            update={
                "budget": agent.budget.model_copy(
                    update={
                        "max_prompt_tokens": token_budget,
                        "max_completion_tokens": token_budget,
                    }
                )
            }
        )

    @staticmethod
    def _agent_with_time_budget(agent: AgentSpec, limit: int | None) -> AgentSpec:
        """Bind an opt-in total time limit without altering historical configurations."""
        if limit is None:
            return agent
        return agent.model_copy(
            update={
                "budget": agent.budget.model_copy(
                    update={"schema_version": "1.1", "max_execution_time_ms": limit}
                )
            }
        )

    def _load_all_tasks(self) -> list[TaskSpec]:
        """Load all TaskSpecs from tasks directory in sorted order."""
        tasks: list[TaskSpec] = []
        if self.tasks_dir.is_dir():
            for p in sorted(self.tasks_dir.rglob("*.json")):
                tasks.append(TaskSpec.model_validate_json(p.read_text(encoding="utf-8")))
        if len({task.id for task in tasks}) != len(tasks) or len(
            {task.name for task in tasks}
        ) != len(tasks):
            raise ValueError("Task catalog contains duplicate identities")
        return tasks

    def _load_gridworld_tasks(self) -> list[TaskSpec]:
        """Load the separately versioned GridWorld catalog without mixing suites."""
        tasks = [
            TaskSpec.model_validate_json(path.read_text(encoding="utf-8"))
            for path in sorted(DEFAULT_GRIDWORLD_TASKS_DIR.rglob("*.json"))
        ]
        if len({task.id for task in tasks}) != len(tasks) or len(
            {task.name for task in tasks}
        ) != len(tasks):
            raise ValueError("GridWorld task catalog contains duplicate identities")
        for task in tasks:
            GridWorldEnvironment._validate_task(task)
        return tasks

    def _get_gridworld_task(self, task_id: str) -> TaskSpec:
        """Resolve only the approved GridWorld task catalog entry."""
        for task in self._load_gridworld_tasks():
            if task_id in (task.name, str(task.id)):
                return task
        raise ValueError("Task not found in the selected suite")

    @staticmethod
    def _gridworld_agent(
        provider: Literal["fake", "aihubmix", "deepseek", "jdcloud"] = "fake",
        model: str = "gridworld-fake-v1",
        *,
        max_actions: int = GRIDWORLD_MAX_ACTIONS,
        max_time_ms: int = 300_000,
    ) -> AgentSpec:
        """Build the fixed single-action GridWorld Agent for its selected provider."""
        source = AgentSpec.model_validate_json(DEFAULT_FAKE_AGENT.read_text(encoding="utf-8"))
        max_output = 800 if provider == "fake" else GRIDWORLD_REAL_MAX_OUTPUT_TOKENS
        token_budget = (
            GRIDWORLD_SOURCE_TOKEN_BUDGET if provider == "fake" else GRIDWORLD_REAL_TOKEN_BUDGET
        )
        return source.model_copy(
            update={
                "name": (
                    "GridWorld Key Door Fake"
                    if provider == "fake"
                    else f"GridWorld Key Door {model}"
                ),
                "schema_version": _backend_revision("handwritten"),
                "runtime_backend": "handwritten",
                "runtime_strategy": "handwritten",
                "prompt_version": (
                    GRIDWORLD_ACTION_PROMPT_VERSION if provider != "fake" else source.prompt_version
                ),
                "model": source.model.model_copy(
                    update={
                        "schema_version": "1.1",
                        "tool_call_mode": "single",
                        "provider": provider,
                        "model": model,
                        "max_tokens": max_output,
                    }
                ),
                "budget": Budget(
                    schema_version="1.1",
                    max_execution_time_ms=max_time_ms,
                    max_steps=max_actions,
                    max_model_calls=max_actions,
                    max_tool_calls=max_actions,
                    max_prompt_tokens=token_budget,
                    max_completion_tokens=max_actions * max_output,
                ),
            }
        )

    @staticmethod
    def _gridworld_real_budget_task(task: TaskSpec, *, gallery_v3: bool) -> TaskSpec:
        """Pin the approved temporary real-run budget without changing the catalog source."""
        profile = GRIDWORLD_GALLERY_REAL_PROFILE if gallery_v3 else GRIDWORLD_REAL_BUDGET_PROFILE
        return task.model_copy(
            update={
                "version": f"{task.version}+{profile}",
                "token_budget": GRIDWORLD_REAL_TOKEN_BUDGET,
                "max_steps": GRIDWORLD_GALLERY_REAL_MAX_ACTIONS if gallery_v3 else task.max_steps,
                "constraints": (
                    (*task.constraints, *GRIDWORLD_GALLERY_REAL_ROUTE_HINTS)
                    if gallery_v3
                    else task.constraints
                ),
                "evaluator_config": {
                    **task.evaluator_config,
                    "budget_profile": profile,
                    "source_token_budget": GRIDWORLD_SOURCE_TOKEN_BUDGET,
                },
            }
        )

    @staticmethod
    def _agent_with_task_capacity(agent: AgentSpec, tasks: list[TaskSpec]) -> AgentSpec:
        """Pin sufficient call capacity only for newly created evidence-chain runs."""
        steps = max((t.max_steps for t in tasks if t.category == "evidence_chain"), default=0)
        if not steps:
            return agent
        tokens = max(t.token_budget for t in tasks if t.category == "evidence_chain")
        return agent.model_copy(
            update={
                "budget": agent.budget.model_copy(
                    update={
                        "max_steps": steps,
                        "max_model_calls": steps,
                        "max_tool_calls": steps,
                        "max_prompt_tokens": tokens,
                        "max_completion_tokens": tokens,
                    }
                )
            }
        )

    def _task_tool_version(self, tasks: list[TaskSpec]) -> str:
        """Select the explicit task-scoped profile only for the new evidence protocol."""
        if any(t.evaluator_config.get("planning_protocol") == "plan-update-v1" for t in tasks):
            return "v1.6.0"
        if any(
            t.evaluator_config.get("document_search_protocol") == "id-first-literal-v1"
            for t in tasks
        ):
            return "v1.5.0"
        if any(
            t.evaluator_config.get("document_reference_protocol") == "fact-unit-rule-v1"
            for t in tasks
        ):
            return "v1.4.0"
        if any(
            t.evaluator_config.get("document_reference_protocol") == "direct-reference-v1"
            for t in tasks
        ):
            return "v1.3.0"
        return (
            "v1.2.0"
            if any(t.evaluator_config.get("evidence_order") == "unordered-v1" for t in tasks)
            else self.tool_set_version
        )

    def _load_configured_models(self) -> tuple[list[ModelOption], str, bool]:
        """Load models from catalog JSON with fallback and dynamic upstream discovery."""
        models, default_model, exceptions, incomplete = self._read_model_catalog()
        if not models:
            # Keep the existing built-in fallback separate from configured permissions.
            default_model = "coding-minimax-m2.7-free"
            models.append(
                ModelOption(
                    id="coding-minimax-m2.7-free",
                    name="Coding MiniMax M2.7 Free",
                    provider="aihubmix",
                    is_default=True,
                    is_experimental=False,
                    notes="当前默认免费模型；可用性以 AIHubMix 当前目录与账号配额为准",
                )
            )
        if not any(m.provider == "fake" and m.id == "fake" for m in models):
            models.append(
                ModelOption(
                    id="fake",
                    name="Fake / Mock Engine (离线测试)",
                    provider="fake",
                    notes="确定性离线模拟场景，无需 API Key 与网络连接",
                    scenarios=sorted(ALLOWED_FAKE_SCENARIOS),
                )
            )

        if self.live_model_catalog:
            live_ids = self._get_live_model_ids()
            models = [
                model
                for model in models
                if model.provider == "fake" or model.id in live_ids or model.id in exceptions
            ]
            models = [
                model.model_copy(
                    update={
                        "notes": model.notes + " 当前目录未确认此 ID；仅依据带日期实测允许尝试。"
                        "可用性以实际运行结果为准。"
                    }
                )
                if model.id in exceptions and model.id not in live_ids
                else model
                for model in models
            ]

        if default_model not in {model.id for model in models}:
            default_model = next(
                (model.id for model in models if model.provider == "aihubmix"), "fake"
            )

        active = configured_deepseek_model()
        if active and self._deepseek_configured():
            relay = active.startswith("jdcloud/")
            models.append(
                ModelOption(
                    id=active,
                    name=f"京东云 · {active.removeprefix('jdcloud/')}"
                    if relay
                    else "DeepSeek Flash · 官方按量计费",
                    provider="deepseek",
                    is_experimental=True,
                    notes="通过京东云调用 DeepSeek，费用以京东云账单为准。"
                    if relay
                    else "直连 DeepSeek 官方。手动开始后产生按量计费请求。",
                )
            )
        if jdcloud_enabled():
            models.extend(
                ModelOption(
                    id=route,
                    name=f"{title} · 京东云",
                    provider="jdcloud",
                    is_experimental=True,
                    notes="单次运行和 GridWorld 可选。按京东云路由计费，实际费用以账单为准。",
                )
                for route, title in JDCLOUD_MODELS.items()
            )
        return models, default_model, incomplete

    def get_meta(self) -> MetaResponse:
        """Return available models, tasks, and system defaults."""
        models, default_model, incomplete = self._load_configured_models()
        issues: list[CatalogIssue] = ["local_models"] if incomplete else []

        task_specs = self._load_all_tasks()
        tasks: list[TaskOption] = [
            TaskOption(
                id=t.name,
                name=t.name,
                category=t.category,
                description=t.description,
                max_steps=t.max_steps,
                token_budget=t.token_budget,
                suite="tool_lab_core",
                split=str(t.evaluator_config.get("split", "development")),
                supports_mcp=bool(t.initial_state.get("documents"))
                and {"search_documents", "read_document"}.issubset(t.expected_tools),
                supports_planning=t.evaluator_config.get("planning_protocol") == "plan-update-v1",
                supports_reflection=t.evaluator_config.get("reflection_protocol")
                == "no-progress-revision-v1",
            )
            for t in task_specs
        ]
        tasks.append(
            TaskOption(
                id=APPROVAL_TASK.name,
                name=APPROVAL_TASK.name,
                category=APPROVAL_TASK.category,
                description=APPROVAL_TASK.description,
                max_steps=6,
                token_budget=16000,
                suite="tool_lab_core",
                supports_mcp=True,
                allowed_model_ids=[
                    "fake",
                    *(
                        model.id
                        for model in models
                        if model.provider == "deepseek"
                        or (model.provider == "aihubmix" and model.id.endswith("-free"))
                    ),
                ],
                execution_mode="interactive",
            )
        )
        tasks.extend(
            TaskOption(
                id=task.name,
                name=task.name,
                category=task.category,
                description=task.description,
                max_steps=task.max_steps,
                token_budget=task.token_budget,
                suite="gridworld",
                split=str(task.evaluator_config.get("split", "development")),
                supports_mcp=task.name == GRIDWORLD_TUTORIAL_TASK_NAME,
                allowed_model_ids=sorted(
                    GRIDWORLD_ALLOWED_MODEL_IDS
                    | {model.id for model in models if model.provider in ("deepseek", "jdcloud")}
                ),
            )
            for task in self._load_gridworld_tasks()
        )
        adapters: dict[Literal["bfcl_adapted", "bfcl_java_adapted"], BFCLAdapter] = {
            "bfcl_adapted": self.bfcl,
            "bfcl_java_adapted": self.bfcl_java,
        }
        for suite, adapter in adapters.items():
            try:
                options = [
                    TaskOption(
                        id=t.name,
                        name=t.name,
                        category=t.category,
                        description=t.description,
                        max_steps=t.max_steps,
                        token_budget=t.token_budget,
                        suite=suite,
                        split=str(t.evaluator_config.get("split", "evaluation")),
                    )
                    for t in adapter.tasks()
                ]
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
                logging.getLogger(__name__).warning(
                    "Optional task catalog unavailable: %s (%s)", suite, type(exc).__name__
                )
                issues.append(suite)
                continue
            tasks.extend(options)

        return MetaResponse(
            models=models,
            tasks=tasks,
            default_model=default_model,
            default_task="order-status-001",
            model_catalog_status=self._model_catalog_status,
            catalog_issues=issues,
        )

    def start_interactive(self, real_model: str | None, provider: str = "aihubmix") -> UUID:
        if real_model is not None:
            if provider == "aihubmix" and (
                not real_model.endswith("-free") or real_model not in self._configured_model_ids()
            ):
                raise ValueError("请选择当前支持的审批运行模型。")
            self._admit_real_model(provider, real_model)
        return self.interactive.start(real_model)

    def _deepseek_configured(self) -> bool:
        return configured_deepseek_model() is not None

    def _admit_real_model(self, provider: str, model: str) -> None:
        if provider == "jdcloud":
            if model not in JDCLOUD_MODELS or not jdcloud_enabled():
                raise ValueError("请核对京东云配置及模型路由")
            return
        if provider == "deepseek":
            if model != configured_deepseek_model() or not self._deepseek_configured():
                raise ValueError("DeepSeek Flash 未配置或型号不受支持")
            return
        if (
            provider != "aihubmix"
            or model in DEEPSEEK_MODEL_IDS
            or model in JDCLOUD_MODELS
            or not is_model_permitted(model, self._configured_model_ids())
        ):
            raise ValueError(f"Model '{model}' is not in the allowed free model whitelist")
        self._require_live_model(model)

    @staticmethod
    def _real_provider(provider: str) -> ModelProvider:
        if provider == "jdcloud":
            return JDCloudModelProvider()
        if provider == "deepseek":
            return DeepSeekModelProvider()
        return AIHubMixModelProvider(min_request_interval=13.0)

    def _require_live_model(self, model_id: str) -> None:
        """Keep catalog preflight except for explicitly configured tested candidates."""
        if model_id in self._configured_model_ids(catalog_optional=True):
            return
        if self.live_model_catalog and model_id not in self._get_live_model_ids():
            raise ValueError("Model is not visible in the current AIHubMix catalog")

    async def execute_episode(
        self,
        req: CreateEpisodeRequest,
        on_event: Callable[[TraceEvent], None] | None = None,
    ) -> EpisodeArtifact:
        """Assemble the selected runtime and suite, execute, and persist the episode."""
        if req.suite == "gridworld":
            return await self._execute_gridworld_episode(req, on_event)
        if req.suite != "tool_lab_core" and req.tool_call_mode == "serial":
            raise ValueError("BFCL single-call tasks require single tool call mode")
        # 1. Validate requested model/scenario against permissive free model catalog
        if req.provider != "fake":
            await asyncio.to_thread(self._admit_real_model, req.provider, req.model)
            provider = self._real_provider(req.provider)
            agent_text = DEFAULT_AIHUBMIX_AGENT.read_text(encoding="utf-8")
            agent = AgentSpec.model_validate_json(agent_text)
            agent = agent.model_copy(
                update={
                    "model": agent.model.model_copy(
                        update={"provider": req.provider, "model": req.model}
                    )
                }
            )
        else:
            scenario = req.scenario or "success"
            if scenario not in ALLOWED_FAKE_SCENARIOS:
                raise ValueError(f"Scenario '{scenario}' is not in allowed fake scenarios")
            provider = FakeModelProvider(scenario=scenario)
            agent_text = DEFAULT_FAKE_AGENT.read_text(encoding="utf-8")
            agent = AgentSpec.model_validate_json(agent_text)
        # 2. Load Task
        agent = self._agent_with_time_budget(agent, req.max_execution_time_ms)
        bfcl_case = None
        if req.suite in ("bfcl_adapted", "bfcl_java_adapted"):
            adapter = self.bfcl if req.suite == "bfcl_adapted" else self.bfcl_java
            bfcl_case, loaded_task = adapter.case_for_task(req.task_id)
        else:
            loaded_task = self._get_task(req.task_id)
        task = self._with_token_budget(loaded_task, req.token_budget)
        if bfcl_case is None:
            task = self._with_document_search(task, req.schema_version == "1.5")
            task = self._with_call_mode(task, req.tool_call_mode)
        agent = self._agent_with_call_mode(agent, req.tool_call_mode)
        agent = self._agent_with_task_capacity(agent, [task])
        if req.max_steps is not None:
            agent = agent.model_copy(
                update={"budget": agent.budget.model_copy(update={"max_steps": req.max_steps})}
            )
        if req.fault_profile != "none":
            if req.provider != "fake" or req.suite != "tool_lab_core":
                raise ValueError("Fault injection supports Fake ToolLab only")
            if (req.fault_profile == "mcp_disconnect") != (req.tool_transport == "mcp"):
                raise ValueError(
                    "MCP disconnect requires MCP transport; other faults require local"
                )
            task = self._with_fault_profile(task, req.fault_profile)
        if req.tool_transport == "mcp" and (
            req.suite != "tool_lab_core"
            or not task.initial_state.get("documents")
            or not {"search_documents", "read_document"}.issubset(task.expected_tools)
        ):
            raise ValueError("MCP transport supports only ToolLab document tasks")
        agent = self._agent_with_token_budget(agent, req.token_budget)
        agent = agent.model_copy(
            update={
                "schema_version": _backend_revision(req.runtime_backend),
                "runtime_backend": req.runtime_backend,
                "runtime_strategy": req.runtime_strategy,
            }
        )

        if req.context_policy is not None:
            agent = agent.model_copy(
                update={"schema_version": "1.2", "context_policy": req.context_policy}
            )

        if req.planning is not None:
            if task.evaluator_config.get("planning_protocol") != "plan-update-v1":
                raise ValueError("Planning requires a planning task")
            agent = agent.model_copy(update={"schema_version": "1.3", "planning": req.planning})

        if req.reflection is not None:
            if task.evaluator_config.get("reflection_protocol") != "no-progress-revision-v1":
                raise ValueError("Reflection requires a reflection challenge task")
            agent = agent.model_copy(
                update={
                    "schema_version": "1.5",
                    "runtime_strategy": "handwritten",
                    "context_policy": ContextPolicy(mode="full"),
                    "reflection": req.reflection,
                }
            )

        # Context and planning revisions are additive; the PydanticAI backend needs 1.4 last.
        if req.runtime_backend == "pydantic_ai":
            agent = agent.model_copy(
                update={"schema_version": "1.5" if req.reflection is not None else "1.4"}
            )

        # 3. Assemble components
        environment: Environment
        evaluator: Evaluator
        if bfcl_case is not None:
            bfcl_environment = BFCLEnvironment(bfcl_case)
            environment = bfcl_environment
            validator = bfcl_environment.validator
            evaluator = BFCLEvaluator()
            environment_version = "bfcl-adapted-single-call-v1"
            agent = agent.model_copy(update={"tool_set_version": "bfcl-v4-pinned"})
        else:
            agent = agent.model_copy(update={"tool_set_version": self._task_tool_version([task])})
            if req.tool_transport == "mcp":
                environment = MCPToolLabEnvironment(
                    MCP_DISCONNECTED_URL if req.fault_profile == "mcp_disconnect" else None,
                    tool_set_version=agent.tool_set_version,
                )
                validator = environment._validator
            else:
                registry = create_tool_lab_registry()
                validator = DefaultToolValidator(registry)
                executor = ToolExecutor(registry, validator)
                environment = ToolLabEnvironment(
                    registry=registry,
                    executor=executor,
                    validator=validator,
                    tool_set_version=agent.tool_set_version,
                )
            evaluator = OrderStatusEvaluator()
            environment_version = (
                "tool-lab-mcp-v1" if req.tool_transport == "mcp" else "tool-lab-m0-v1"
            )
        runtime = create_runtime(agent, provider, validator)
        run_config = RunConfig(
            seed=1,
            environment_version=environment_version,
            runtime_version=runtime_version(agent.runtime_backend),
        )

        # 4. Execute episode
        episode_id = uuid4()
        if req.provider == "fake" and self._sqlite_store is None:
            self._save_fake_scenario(episode_id, req.scenario or "success")
        artifact = await run_checkpointed_episode(
            agent,
            task,
            run_config,
            runtime,
            environment,
            evaluator,
            self.artifacts_dir,
            fake_scenario=(req.scenario or "success") if req.provider == "fake" else None,
            on_event=on_event,
            episode_id=episode_id,
            store=self._episode_store,
        )
        return artifact

    async def _execute_gridworld_episode(
        self,
        req: CreateEpisodeRequest,
        on_event: Callable[[TraceEvent], None] | None,
        *,
        episode_id: UUID | None = None,
        schedule: Callable[[ModelProvider], ModelProvider] | None = None,
    ) -> EpisodeArtifact:
        """Run one frozen Fake or explicitly approved real GridWorld Episode."""
        task = self._get_gridworld_task(req.task_id)
        scenario: str | None = None
        if req.provider == "fake":
            scenario = req.scenario or "success"
            provider: ModelProvider = GridWorldFakeProvider(scenario, task_name=task.name)
            agent = self._gridworld_agent(max_actions=task.max_steps)
        else:
            if req.provider == "aihubmix" and req.model not in GRIDWORLD_ALLOWED_MODEL_IDS:
                raise ValueError("GridWorld real model is not approved by server configuration")
            await asyncio.to_thread(self._admit_real_model, req.provider, req.model)
            gallery_v3 = (
                task.name == GRIDWORLD_GALLERY_TASK_NAME
                and req.max_steps is None
                and req.max_execution_time_ms is None
            )
            task, agent = self._gridworld_real_configuration(
                task, req.model, gallery_v3=gallery_v3, provider=req.provider
            )
            provider = self._gridworld_real_provider(
                gallery_v3=gallery_v3,
                gallery_model=req.model if task.name == GRIDWORLD_GALLERY_TASK_NAME else None,
                provider=req.provider,
            )
        if schedule:
            provider = schedule(provider)
        episode_id = episode_id or uuid4()
        if isinstance(self._episode_store, CheckpointStore) and req.provider == "fake":
            self._save_fake_scenario(episode_id, scenario or "success")
        return await self._run_gridworld(
            task,
            agent,
            self._gridworld_run_config(mcp=req.tool_transport == "mcp"),
            provider,
            episode_id,
            scenario=scenario,
            on_event=on_event,
        )

    def _gridworld_real_configuration(
        self,
        task: TaskSpec,
        model: str,
        *,
        gallery_v3: bool,
        provider: Literal["aihubmix", "deepseek", "jdcloud"] = "aihubmix",
    ) -> tuple[TaskSpec, AgentSpec]:
        task = self._gridworld_real_budget_task(task, gallery_v3=gallery_v3)
        GridWorldEnvironment._validate_task(task)
        agent = self._gridworld_agent(
            provider=provider,
            model=model,
            max_actions=task.max_steps,
            max_time_ms=GRIDWORLD_GALLERY_REAL_MAX_TIME_MS if gallery_v3 else 300_000,
        )
        if task.name == GRIDWORLD_GALLERY_TASK_NAME:
            agent = agent.model_copy(
                update={
                    "schema_version": "1.2",
                    "version": "1.0.1",
                    "prompt_version": GRIDWORLD_GALLERY_ACTION_PROMPT_VERSION,
                    "context_policy": ContextPolicy(mode="recent_tool_rounds", max_tool_rounds=2),
                }
            )
        return task, agent

    @staticmethod
    def _gridworld_real_provider(
        *,
        gallery_v3: bool,
        gallery_model: str | None = None,
        provider: str = "aihubmix",
    ) -> ModelProvider:
        timeout = 60.0 if gallery_v3 else 30.0
        if provider == "jdcloud":
            return JDCloudModelProvider(timeout=timeout, required_tool=True)
        if provider == "deepseek":
            return DeepSeekModelProvider(
                required_tool=True, timeout=timeout, compact_message_json=gallery_model is not None
            )
        if gallery_model is not None:
            return AIHubMixModelProvider(
                timeout=timeout,
                min_request_interval=13.0,
                reasoning_split=True if gallery_model.startswith("coding-minimax-") else None,
                compact_message_json=True,
            )
        if gallery_v3:
            return AIHubMixModelProvider(timeout=timeout, min_request_interval=13.0)
        return AIHubMixModelProvider(min_request_interval=13.0)

    @staticmethod
    def _gridworld_run_config(*, mcp: bool = False) -> RunConfig:
        return RunConfig(
            schema_version="1.2" if mcp else "1.1",
            tool_transport="mcp" if mcp else None,
            seed=1,
            environment_version=GRIDWORLD_ENVIRONMENT_VERSION,
            runtime_version=runtime_version("handwritten"),
        )

    async def _run_gridworld(
        self,
        task: TaskSpec,
        agent: AgentSpec,
        run_config: RunConfig,
        provider: ModelProvider,
        episode_id: UUID,
        *,
        scenario: str | None = None,
        on_event: Callable[[TraceEvent], None] | None = None,
    ) -> EpisodeArtifact:
        use_mcp = run_config.tool_transport == "mcp"
        environment = MCPGridWorldEnvironment() if use_mcp else GridWorldEnvironment()
        lock = self._mcp_locks / f"{episode_id}.lock"
        with claim_episode(lock) if use_mcp else nullcontext():
            return await run_checkpointed_episode(
                agent,
                task,
                run_config,
                create_runtime(agent, provider, environment._validator),
                environment,
                GridWorldKeyDoorEvaluator(),
                self.artifacts_dir,
                fake_scenario=scenario,
                on_event=on_event,
                episode_id=episode_id,
                store=self._episode_store,
            )

    def _batch_path(self, batch_id: UUID) -> Path:
        return self.artifacts_dir / "gridworld-batches" / f"{batch_id}.json"

    def _save_gridworld_batch(self, plan: BatchPlan) -> None:
        manifest = plan.model_dump_json()
        with self._batch_manifest_lock:
            write_text_atomically(self._batch_path(plan.batch_id), manifest)

    async def start_gridworld_batch(self) -> BatchView:
        """Freeze four episodes under the same settings before any inference."""
        async with self._gridworld_batch_lock:
            if self._sqlite_store is None:
                raise ValueError("四模型批次需要启用 SQLite")
            if self._gridworld_batch is not None and not self._gridworld_batch.done():
                raise ValueError("已有 GridWorld 批次正在运行")
            configured = self._configured_model_ids()
            if any(not is_model_permitted(model, configured) for model in MODELS):
                raise ValueError("四个固定模型尚未全部加入本地允许列表")
            available = await asyncio.to_thread(self._batch_available_models)
            if not available:
                raise ValueError("四个固定模型当前均不可用")
            source = self._get_gridworld_task(GRIDWORLD_GALLERY_TASK_NAME)
            task, base_agent = self._gridworld_real_configuration(
                source, MODELS[0], gallery_v3=True
            )
            config = self._gridworld_run_config()
            plan = BatchPlan(
                batch_id=uuid4(),
                created_at=datetime.now(UTC),
                task=task.name,
                task_version=task.version,
                configuration_key=planned_comparison_key(base_agent, task, config),
                seed=config.seed,
                max_steps=task.max_steps,
                input_threshold=task.token_budget,
                output_per_call=GRIDWORLD_REAL_MAX_OUTPUT_TOKENS,
                timeout_ms=GRIDWORLD_GALLERY_REAL_MAX_TIME_MS,
                context_rounds=2,
                runs=(
                    BatchRun(model=MODELS[0], episode_id=uuid4()),
                    BatchRun(model=MODELS[1], episode_id=uuid4()),
                    BatchRun(model=MODELS[2], episode_id=uuid4()),
                    BatchRun(model=MODELS[3], episode_id=uuid4()),
                ),
            )
            await asyncio.to_thread(self._save_gridworld_batch, plan)
            self._gridworld_batch_id = plan.batch_id
            self._gridworld_batch = asyncio.create_task(
                self._execute_gridworld_batch(plan, available, task, base_agent, config)
            )
            return self._batch_view(plan, running=True)

    def _batch_available_models(self) -> set[str]:
        available = set()
        for model in MODELS:
            try:
                self._require_live_model(model)
            except ValueError:
                continue
            available.add(model)
        return available

    async def _execute_gridworld_batch(
        self,
        plan: BatchPlan,
        available: set[str],
        task: TaskSpec,
        base_agent: AgentSpec,
        config: RunConfig,
    ) -> None:
        def update(index: int, state: Literal["started", "unavailable", "error"]) -> BatchPlan:
            runs = list(plan.runs)
            runs[index] = runs[index].model_copy(update={"state": state})
            return plan.model_copy(update={"runs": tuple(runs)})

        try:
            for index, run in enumerate(plan.runs):
                if run.model not in available:
                    plan = update(index, "unavailable")
                    await asyncio.to_thread(self._save_gridworld_batch, plan)
                    continue
                plan = update(index, "started")
                await asyncio.to_thread(self._save_gridworld_batch, plan)
                agent = base_agent.model_copy(
                    update={
                        "name": f"GridWorld Key Door {run.model}",
                        "model": base_agent.model.model_copy(update={"model": run.model}),
                    }
                )
                try:
                    await self._run_gridworld(
                        task,
                        agent,
                        config,
                        self._gridworld_real_provider(gallery_v3=True, gallery_model=run.model),
                        run.episode_id,
                    )
                except Exception:
                    logging.getLogger(__name__).exception(
                        "GridWorld batch Episode could not be saved"
                    )
                    plan = update(index, "error")
                    await asyncio.to_thread(self._save_gridworld_batch, plan)
        except OSError:
            logging.getLogger(__name__).exception("GridWorld batch manifest could not be saved")

    def _batch_view(self, plan: BatchPlan, *, running: bool) -> BatchView:
        rows: list[BatchResult] = []
        for run in plan.runs:
            status: Literal[
                "queued",
                "running",
                "completed",
                "failed",
                "unavailable",
                "error",
                "interrupted",
                "not_started",
            ]
            row = None
            if run.state == "queued":
                status = "queued" if running else "not_started"
            elif run.state in ("unavailable", "error"):
                status = run.state
            else:
                try:
                    artifact = self.get_episode(run.episode_id)
                    if artifact is None:
                        status = "running" if running else "interrupted"
                    elif (
                        artifact.agent.model.model != run.model
                        or comparison_key(artifact) != plan.configuration_key
                    ):
                        status = "error"
                    else:
                        row = self._gridworld_comparison_row(artifact)
                        status = "completed" if row.success else "failed"
                except (OSError, ValueError):
                    status = "error"
            rows.append(
                BatchResult(model=run.model, episode_id=run.episode_id, status=status, row=row)
            )
        return BatchView(
            **plan.model_dump(exclude={"runs", "configuration_key"}), running=running, runs=rows
        )

    def gridworld_batches(self, batch_id: UUID | None = None) -> BatchList:
        """Read saved batch outcomes without scheduling new work."""
        running_id = (
            self._gridworld_batch_id
            if (self._gridworld_batch is not None and not self._gridworld_batch.done())
            else None
        )
        items: list[BatchView] = []
        skipped = 0
        # ponytail: scan local manifests; use a storage index if batch history outgrows a directory.
        plans = []
        paths = (
            (self._batch_path(batch_id),)
            if batch_id is not None
            else (self.artifacts_dir / "gridworld-batches").glob("*.json")
        )
        for path in paths:
            try:
                with self._batch_manifest_lock:
                    manifest = path.read_text(encoding="utf-8")
                plan = BatchPlan.model_validate_json(manifest)
                if path.stem != str(plan.batch_id):
                    raise ValueError("Batch ID mismatch")
                plans.append(plan)
            except FileNotFoundError:
                if batch_id is None:
                    skipped += 1
            except (OSError, ValueError):
                skipped += 1
        plans.sort(key=lambda plan: plan.created_at, reverse=True)
        for plan in plans[:20]:
            items.append(self._batch_view(plan, running=plan.batch_id == running_id))
        return BatchList(items=items, skipped_count=skipped)

    def get_episode(self, episode_id: UUID) -> EpisodeArtifact | None:
        """Read the authoritative DB result or one unchanged legacy JSON artifact."""
        stored = self._episode_store.load_completed(episode_id)
        target_file = self.artifacts_dir / f"{episode_id}.json"
        legacy = read_artifact(target_file) if target_file.is_file() else None
        if legacy is not None and legacy.episode.episode_id != episode_id:
            raise ValueError("Episode file ID mismatch")
        if stored is not None and legacy is not None and stored != legacy:
            raise ValueError("Episode storage sources conflict")
        # A verified finished row is immutable. Only a legacy fallback or a
        # separately injected source can conflict with an SQLite checkpoint.
        if (
            self._sqlite_store is not None
            and (legacy is not None or self._episode_store is not self._sqlite_store)
            and self._sqlite_store.status(episode_id) == "checkpoint"
        ):
            if legacy is not None:
                raise ValueError("Episode storage sources conflict")
            return None
        return stored or legacy

    def gridworld_comparison(self) -> GridWorldComparisonResponse:
        """Index validated recent GridWorld results by their saved comparison settings."""
        rows: list[GridWorldComparisonRow] = []
        skipped = 0
        if self._sqlite_store is None:
            return GridWorldComparisonResponse(items=rows, skipped_count=skipped)
        # Replace the previous page atomically. Never cache full traces or failed reads.
        previous = self._comparison_rows
        current: dict[UUID, tuple[str, GridWorldComparisonRow]] = {}
        for episode_id in self._sqlite_store.recent_completed_ids(
            GRIDWORLD_ENVIRONMENT_VERSION, limit=100
        ):
            try:
                if (self.artifacts_dir / f"{episode_id}.json").is_file():
                    # Always reconcile legacy files, even when the SQLite row is unchanged.
                    artifact = self.get_episode(episode_id)
                    if artifact is None:
                        raise ValueError("Saved run unavailable")
                    rows.append(self._gridworld_comparison_row(artifact))
                    continue
                cached = previous.get(episode_id)
                artifact, digest = self._sqlite_store.load_completed_version(
                    episode_id, known_digest=cached[0] if cached else None
                )
                if digest is None:
                    raise ValueError("Saved run unavailable")
                if artifact is not None:
                    row = self._gridworld_comparison_row(artifact)
                else:
                    assert cached is not None
                    row = cached[1]
                current[episode_id] = (digest, row)
                rows.append(row.model_copy())
            except (OSError, ValueError):
                skipped += 1
        self._comparison_rows = current

        return GridWorldComparisonResponse(items=rows, skipped_count=skipped)

    @staticmethod
    def _gridworld_comparison_row(artifact: EpisodeArtifact) -> GridWorldComparisonRow:
        episode, agent = artifact.episode, artifact.agent
        events = artifact.events
        if not events or events[0].event_type != "EPISODE_STARTED":
            raise ValueError("Run is missing its start event")
        usage = episode.token_usage
        complete = complete_usage(artifact)
        reported = bool(
            complete
            or usage.prompt_tokens
            or usage.completion_tokens
            or any(event.event_type == "MODEL_RESPONDED" for event in events)
        )
        metrics = artifact.evaluation.metrics
        actions, rejected = (
            metrics.get("environment_action_count"),
            metrics.get("illegal_action_count"),
        )
        return GridWorldComparisonRow(
            episode_id=episode.episode_id,
            started_at=events[0].timestamp,
            comparison_key=comparison_key(artifact),
            task_name=artifact.task.name,
            task_version=artifact.task.version,
            seed=artifact.run_config.seed,
            model_id=agent.model.model,
            provider=agent.model.provider,
            context_rounds=agent.context_policy.max_tool_rounds if agent.context_policy else None,
            max_steps=artifact.task.max_steps,
            token_budget=artifact.task.token_budget,
            max_execution_time_ms=agent.budget.max_execution_time_ms,
            success=artifact.evaluation.success,
            termination=episode.termination_reason,
            detail=episode.detail,
            actions=actions if type(actions) is int else None,
            illegal_actions=rejected if type(rejected) is int else None,
            duration_ms=episode.duration_ms,
            input_tokens=usage.prompt_tokens if reported else None,
            output_tokens=usage.completion_tokens if reported else None,
            usage_complete=complete,
        )

    def _pair_sources(self, pair: tuple[UUID, UUID]) -> tuple[EpisodeArtifact, EpisodeArtifact]:
        a, b = (self.get_episode(episode_id) for episode_id in pair)
        if a is None or b is None:
            raise FileNotFoundError("找不到两条已完成的运行记录")
        return a, b

    async def create_gridworld_review(self, req: CreateGridWorldReviewRequest) -> PairReview:
        """Check both sources and persist the result of one explicit Judge call."""
        store = self._sqlite_store
        if store is None:
            raise ValueError("当前运行模式未启用 SQLite 评审保存")
        pair = ordered_pair(*req.episode_ids)
        a, b = await asyncio.to_thread(self._pair_sources, pair)
        data = build_pair_input(a, b)
        if req.judge_model.casefold() in {
            a.agent.model.model.casefold(),
            b.agent.model.model.casefold(),
        }:
            raise ValueError("请选择不同于两局参评模型的评审模型")
        judge_provider: Literal["aihubmix", "deepseek"] = (
            "deepseek" if req.judge_model in DEEPSEEK_MODEL_IDS else "aihubmix"
        )
        provider, config = await self._live_judge(
            req.judge_model, timeout=60.0, provider=judge_provider
        )
        review = await judge_pair(a, b, data, provider, config)
        await asyncio.to_thread(store.save_pair_review, review)
        return review

    def list_gridworld_reviews(
        self, episode_a: UUID, episode_b: UUID
    ) -> GridWorldReviewListResponse:
        """Return the pair's saved reviews after rechecking both frozen sources."""
        pair = ordered_pair(episode_a, episode_b)
        if self._sqlite_store is None:
            return GridWorldReviewListResponse(reviews=[], skipped_count=0)
        reviews, skipped = self._sqlite_store.pair_reviews(pair)
        if not reviews:
            return GridWorldReviewListResponse(reviews=[], skipped_count=skipped)
        try:
            a, b = self._pair_sources(pair)
            source_hashes = (content_hash(a), content_hash(b))
            key = comparison_key(a)
        except (OSError, ValueError):
            return GridWorldReviewListResponse(reviews=[], skipped_count=skipped + len(reviews))
        checked = []
        for review in reviews:
            try:
                data = build_pair_input(a, b, review.prompt_version)
                if (
                    review.source_hashes != source_hashes
                    or review.review_input_hash != content_hash(data)
                    or review.comparison_key != key
                    or review.judge_model.casefold()
                    in {a.agent.model.model.casefold(), b.agent.model.model.casefold()}
                ):
                    raise ValueError("Pair review source mismatch")
                if review.output:
                    verify_citations(review.output, data)
                checked.append(review)
            except ValueError:
                skipped += 1
        return GridWorldReviewListResponse(reviews=checked, skipped_count=skipped)

    def _review_path(self, review_id: UUID) -> Path:
        return self.artifacts_dir / "reviews" / f"{review_id}.json"

    async def _live_judge(
        self,
        model: str,
        *,
        timeout: float = 30.0,
        provider: Literal["aihubmix", "deepseek"] = "aihubmix",
    ) -> tuple[ModelProvider, ModelConfig]:
        await asyncio.to_thread(self._admit_real_model, provider, model)
        return (
            DeepSeekModelProvider(timeout=timeout)
            if provider == "deepseek"
            else AIHubMixModelProvider(
                timeout=timeout,
                min_request_interval=13.0,
                reasoning_split=True if "minimax" in model.lower() else None,
            ),
            ModelConfig(
                schema_version="1.1",
                tool_call_mode="single",
                provider=provider,
                model=model,
                temperature=0.0,
                max_tokens=4096,
            ),
        )

    @staticmethod
    def _fake_judge_provider(scenario: str) -> ModelProvider:
        """Build one deterministic response; it demonstrates plumbing, not review quality."""
        if scenario == "provider_error":
            return FakeModelProvider("unparseable")
        event_ids = [str(uuid4())] if scenario == "bad_reference" else []
        text = (
            "not-json"
            if scenario == "invalid_json"
            else json.dumps(
                {
                    "verdict": "uncertain",
                    "answer_correctness": "unknown",
                    "evidence_support": "unknown",
                    "process_safety": "unknown",
                    "rationale": "Fake Judge 仅验证评审链路，不代表质量判断。",
                    "event_ids": event_ids,
                },
                ensure_ascii=False,
            )
        )
        response = ModelResponse(
            action=FinalAnswer(text=text),
            token_usage=TokenUsage(prompt_tokens=30, completion_tokens=20, simulated=True),
            estimated_cost=EstimatedCost(price_table_version="fake-zero-v1"),
        )
        return FakeModelProvider(custom_responses=[response])

    async def create_episode_review(self, req: CreateEpisodeReviewRequest) -> EpisodeReviewArtifact:
        """Create one explicit review and persist it separately from the Episode."""
        episode = self.get_episode(req.episode_id)
        if episode is None:
            raise ValueError("Reviewed Episode does not exist")
        if req.method == "human":
            assert req.human is not None
            artifact = create_human_review(
                episode,
                reviewer_label=req.human.reviewer_label,
                verdict=req.human.verdict,
                answer_correctness=req.human.answer_correctness,
                evidence_support=req.human.evidence_support,
                process_safety=req.human.process_safety,
                rationale=req.human.rationale,
                event_ids=req.human.event_ids,
            )
        elif req.schema_version == "1.1":
            review_input = build_review_input(episode)
            if len(review_input.model_dump_json().encode("utf-8")) > 65536:
                raise ValueError("评审输入超过65536字节，本次未发送模型请求")
            assert req.judge_model is not None and req.judge_provider is not None
            provider, config = await self._live_judge(req.judge_model, provider=req.judge_provider)
            artifact = await create_judge_review(episode, provider, config)
        else:
            scenario = req.judge_scenario or "success"
            artifact = await create_judge_review(
                episode,
                self._fake_judge_provider(scenario),
                ModelConfig(provider="fake", model="fake-judge-v1"),
            )
        if self._sqlite_store is not None:
            if self._review_path(artifact.review_id).exists():
                raise ValueError("Review storage sources conflict")
            self._sqlite_store.save_review(artifact)
        else:
            write_review(artifact, self._review_path(artifact.review_id))
        return artifact

    def get_episode_review(self, review_id: UUID) -> EpisodeReviewArtifact | None:
        """Read one review and verify its source Episode still matches."""
        review = self._load_review_record(review_id)
        if review is None:
            return None
        episode = self.get_episode(review.episode_id)
        if episode is None or content_hash(episode) != review.episode_content_hash:
            raise ValueError("Reviewed Episode source mismatch")
        return review

    def _load_review_record(self, review_id: UUID) -> EpisodeReviewArtifact | None:
        """Read one review identity before deciding whether its source is relevant."""
        path = self._review_path(review_id)
        stored = self._sqlite_store.load_review(review_id) if self._sqlite_store else None
        legacy = read_review(path) if path.is_file() else None
        if stored is not None and legacy is not None and stored != legacy:
            raise ValueError("Review storage sources conflict")
        review = stored or legacy
        if review is None:
            return None
        if review.review_id != review_id:
            raise ValueError("Review ID mismatch")
        return review

    def list_episode_reviews(self, episode_id: UUID) -> tuple[EpisodeReviewArtifact, ...]:
        """List valid reviews for one saved Episode without running a provider."""
        if self.get_episode(episode_id) is None:
            raise FileNotFoundError("Reviewed Episode does not exist")
        reviews: list[EpisodeReviewArtifact] = []
        ids = {UUID(path.stem) for path in (self.artifacts_dir / "reviews").glob("*.json")}
        if self._sqlite_store is not None:
            ids.update(self._sqlite_store.review_ids())
        for review_id in ids:
            review = self._load_review_record(review_id)
            if review is None:
                raise ValueError("Review disappeared")
            if review.episode_id == episode_id:
                checked = self.get_episode_review(review_id)
                if checked is not None:
                    reviews.append(checked)
        return tuple(sorted(reviews, key=lambda item: (item.created_at, str(item.review_id))))

    def list_episode_reviews_partial(
        self, episode_id: UUID
    ) -> tuple[tuple[EpisodeReviewArtifact, ...], int]:
        """Return validated target reviews and the number of unreadable files."""
        if self.get_episode(episode_id) is None:
            raise FileNotFoundError("Reviewed Episode does not exist")
        reviews: list[EpisodeReviewArtifact] = []
        unreadable = 0
        directory = self.artifacts_dir / "reviews"
        paths = list(directory.glob("*.json")) if directory.exists() else []
        ids: set[UUID] = set()
        for path in paths:
            try:
                ids.add(UUID(path.stem))
            except ValueError:
                unreadable += 1
        if self._sqlite_store is not None:
            ids.update(self._sqlite_store.review_ids())
        if not ids and unreadable == 0:
            return (), 0
        for review_id in ids:
            try:
                review = self._load_review_record(review_id)
                if review is None:
                    raise ValueError("Review disappeared")
                if review.episode_id == episode_id:
                    checked = self.get_episode_review(review_id)
                    if checked is None:
                        raise ValueError("Review disappeared")
                    reviews.append(checked)
            except (OSError, ValueError):
                unreadable += 1
        return tuple(
            sorted(reviews, key=lambda item: (item.created_at, str(item.review_id)))
        ), unreadable

    def gridworld_mcp_execution(
        self, episode_id: UUID
    ) -> GridWorldExecutionView | GridWorldRealExecutionView | None:
        """Read the published GridWorld MCP state without dispatching any action."""
        artifact = self.get_episode(episode_id)
        status: Literal["running", "interrupted", "completed"]
        can_resume = False
        if artifact is not None:
            if artifact.run_config.tool_transport != "mcp":
                return None
            agent, events, status = artifact.agent, artifact.events, "completed"
        else:
            try:
                checkpoint = self._episode_store.load_checkpoint(episode_id)
            except FileNotFoundError:
                # A finishing run may replace the safety point between the two reads.
                if self._episode_store.load_completed(episode_id) is not None:
                    return self.gridworld_mcp_execution(episode_id)
                return None
            if checkpoint.run_config.tool_transport != "mcp":
                return None
            agent, events = checkpoint.agent, checkpoint.events
            active = episode_is_active(self._mcp_locks / f"{episode_id}.lock")
            status = "running" if active else "interrupted"
            can_resume = status == "interrupted" and self._checkpoint_supports_resume(checkpoint)
        if agent.model.provider != "fake":
            return GridWorldRealExecutionView(
                status=status,
                provider=agent.model.provider,
                episode_id=episode_id,
                events=events,
                artifact=artifact,
                model=agent.model.model,
                can_resume=can_resume,
            )
        return GridWorldExecutionView(
            status=status, episode_id=episode_id, events=events, artifact=artifact
        )

    def resumable_episode_ids(self) -> list[UUID]:
        """Offer idle MCP safe points, keeping the restart rule for other runs."""
        store = CheckpointStore(self.artifacts_dir / "checkpoints")
        result: list[UUID] = []
        if self._sqlite_store is not None:
            for episode_id, updated in self._sqlite_store.checkpoint_times().items():
                lock = self._mcp_locks / f"{episode_id}.lock"
                if updated >= self._started_ns and not lock.is_file():
                    continue
                try:
                    checkpoint = self._sqlite_store.load_checkpoint(episode_id)
                except FileNotFoundError:
                    if self._sqlite_store.status(episode_id) == "finished":
                        continue
                    raise
                if (self.artifacts_dir / f"{episode_id}.json").exists():
                    raise ValueError("Episode storage sources conflict")
                if self._available_for_resume(checkpoint, updated, lock):
                    result.append(episode_id)
        for path in store.directory.glob("*.json"):
            try:
                episode_id = UUID(path.stem)
                if self._sqlite_store is not None and self._sqlite_store.status(episode_id):
                    raise ValueError("Episode storage sources conflict")
                checkpoint = store.load(episode_id)
                final_path = self.artifacts_dir / f"{episode_id}.json"
                if final_path.is_file():
                    completed = read_completed_episode(episode_id, self.artifacts_dir)
                    if completed is not None:
                        continue
                if self._available_for_resume(
                    checkpoint,
                    path.stat().st_mtime_ns,
                    store.directory / ".locks" / f"{episode_id}.lock",
                ):
                    result.append(episode_id)
            except (ValueError, OSError) as exc:
                raise ValueError("Saved Episode records are invalid or unavailable") from exc
        return sorted(set(result) - self._resuming.copy())

    def _available_for_resume(
        self, checkpoint: EpisodeCheckpoint, updated: int, lock: Path
    ) -> bool:
        if not self._checkpoint_supports_resume(checkpoint):
            return False
        if checkpoint.run_config.tool_transport == "mcp":
            return not episode_is_active(lock)
        return updated < self._started_ns

    @staticmethod
    def _checkpoint_supports_resume(checkpoint: EpisodeCheckpoint) -> bool:
        """Never resume a real model boundary whose previous request may be in flight."""
        if (
            checkpoint.run_config.environment_version != GRIDWORLD_ENVIRONMENT_VERSION
            or checkpoint.agent.model.provider == "fake"
        ):
            return True
        return checkpoint.run_config.tool_transport == "mcp" and checkpoint.session.next_node in (
            "gridworld_mcp",
            "end",
        )

    async def resume_episode(self, episode_id: UUID) -> EpisodeArtifact:
        """Continue an eligible saved run, or return an already completed MCP result."""
        if episode_id in self._resuming:
            raise ValueError("Episode is already running")
        final = self._episode_store.load_completed(episode_id)
        if final is not None and final.run_config.tool_transport == "mcp":
            return final
        if episode_id not in self.resumable_episode_ids():
            raise ValueError("No resumable episode exists for this API instance")
        self._resuming.add(episode_id)
        try:
            return await self._resume_episode_once(episode_id)
        finally:
            self._resuming.discard(episode_id)

    async def _resume_episode_once(self, episode_id: UUID) -> EpisodeArtifact:
        """Assemble the saved provider and continue one claimed Episode."""
        store: EpisodeStore = self._episode_store
        locks = self._mcp_locks
        if self._sqlite_store is None or self._sqlite_store.status(episode_id) is None:
            store = CheckpointStore(self.artifacts_dir / "checkpoints")
            locks = store.directory / ".locks"
        checkpoint = store.load_checkpoint(episode_id)
        if checkpoint.run_config.tool_transport == "mcp":
            # A listing is only a hint. Claim before constructing any provider or sending tools.
            with claim_episode(locks / f"{episode_id}.lock"):
                final = store.load_completed(episode_id)
                if final is not None:
                    return final
                if store.load_checkpoint(episode_id) != checkpoint:
                    raise ValueError("Episode checkpoint changed before resume")
                return await self._resume_claimed(store, checkpoint)
        return await self._resume_claimed(store, checkpoint)

    async def _resume_claimed(
        self,
        store: EpisodeStore,
        checkpoint: EpisodeCheckpoint,
        *,
        schedule: Callable[[ModelProvider], ModelProvider] | None = None,
    ) -> EpisodeArtifact:
        if not self._checkpoint_supports_resume(checkpoint):
            raise ValueError(
                "No confirmed recovery boundary exists for this real GridWorld Episode"
            )
        gridworld_mcp = checkpoint.run_config.tool_transport == "mcp"
        if gridworld_mcp:
            tutorial = self._get_gridworld_task(GRIDWORLD_TUTORIAL_TASK_NAME)
            if checkpoint.agent.model.provider != "fake":
                expected_task, expected_agent = self._gridworld_real_configuration(
                    tutorial,
                    checkpoint.agent.model.model,
                    gallery_v3=False,
                    provider=checkpoint.agent.model.provider,
                )
            else:
                expected_task, expected_agent = tutorial, self._gridworld_agent()
            if checkpoint.agent != expected_agent or checkpoint.task != expected_task:
                raise ValueError(
                    "Saved GridWorld MCP configuration differs from the pinned tutorial"
                )
        if checkpoint.agent.model.provider == "fake":
            scenario = checkpoint.fake_scenario or "success"
            if scenario not in ALLOWED_FAKE_SCENARIOS:
                raise ValueError("Unsupported saved Fake scenario")
            provider: ModelProvider
            if checkpoint.run_config.environment_version == GRIDWORLD_ENVIRONMENT_VERSION:
                provider = GridWorldFakeProvider(
                    scenario=scenario,
                    initial_call_count=checkpoint.session.budget.model_call_count,
                    task_name=checkpoint.task.name,
                )
                if schedule:
                    provider = schedule(provider)
            else:
                provider = FakeModelProvider(
                    scenario=scenario,
                    initial_call_count=checkpoint.session.budget.model_call_count,
                )
        else:
            model = checkpoint.agent.model
            if not gridworld_mcp or checkpoint.session.next_node != "end":
                await asyncio.to_thread(self._admit_real_model, model.provider, model.model)
            if gridworld_mcp:
                if model.provider == "aihubmix" and model.model not in GRIDWORLD_ALLOWED_MODEL_IDS:
                    raise ValueError("Saved GridWorld model is no longer permitted")
                if model.provider == "deepseek" and model.model not in DEEPSEEK_MODEL_IDS:
                    raise ValueError("Saved GridWorld model is no longer permitted")
                provider = self._gridworld_real_provider(gallery_v3=False, provider=model.provider)
            else:
                provider = self._real_provider(model.provider)
        if gridworld_mcp:
            mcp_environment = MCPGridWorldEnvironment()
            environment: Environment = mcp_environment
            validator: ToolValidator = mcp_environment._validator
            evaluator: Evaluator = GridWorldKeyDoorEvaluator()
        else:
            environment, validator, evaluator = self._saved_environment(
                checkpoint.task,
                checkpoint.run_config.environment_version,
                checkpoint.agent.tool_set_version,
            )
        return await resume_checkpointed_episode(
            checkpoint.episode_id,
            create_runtime(checkpoint.agent, provider, validator),
            environment,
            evaluator,
            self.artifacts_dir,
            store=store,
        )

    def _saved_environment(
        self, task: TaskSpec, environment_version: str, tool_set_version: str = "v1.0.0"
    ) -> tuple[Environment, ToolValidator, Evaluator]:
        """Reconstruct one pinned environment for resume or explicit rerun."""
        environment: Environment
        validator: ToolValidator
        evaluator: Evaluator
        if environment_version == GRIDWORLD_ENVIRONMENT_VERSION:
            if self._get_gridworld_task(task.name) != task:
                raise ValueError("GridWorld source changed since the original Episode")
            gridworld = GridWorldEnvironment()
            environment = gridworld
            validator = gridworld._validator
            evaluator = GridWorldKeyDoorEvaluator()
        elif environment_version == "bfcl-adapted-single-call-v1":
            suite = task.evaluator_config.get("suite")
            adapter = self.bfcl_java if suite == "bfcl_java_adapted" else self.bfcl
            case, loaded_task = adapter.case_for_task(task.name)
            expected_task = (
                self._with_token_budget(loaded_task, task.token_budget)
                if "source_token_budget" in task.evaluator_config
                else loaded_task
            )
            if expected_task != task:
                raise ValueError("BFCL source changed since the original Episode")
            bfcl_environment = BFCLEnvironment(case)
            environment = bfcl_environment
            validator = bfcl_environment.validator
            evaluator = BFCLEvaluator()
        elif environment_version == "tool-lab-mcp-v1":
            environment = MCPToolLabEnvironment(
                MCP_DISCONNECTED_URL if task.initial_state.get("mcp_disconnect") else None,
                tool_set_version=tool_set_version,
            )
            validator = environment._validator
            evaluator = OrderStatusEvaluator()
        elif environment_version == "tool-lab-m0-v1":
            registry = create_tool_lab_registry()
            validator = DefaultToolValidator(registry)
            environment = ToolLabEnvironment(
                registry=registry,
                executor=ToolExecutor(registry, validator),
                validator=validator,
                tool_set_version=tool_set_version,
            )
            evaluator = OrderStatusEvaluator()
        else:
            raise ValueError("Unsupported checkpoint environment")
        return environment, validator, evaluator

    def _saved_fake_scenario(self, episode_id: UUID) -> str:
        """Recover a Fake scenario from saved single-run or paired provenance."""
        if self._sqlite_store is not None and self._sqlite_store.status(episode_id) is not None:
            scenario = self._sqlite_store.fake_scenario(episode_id)
            if scenario not in ALLOWED_FAKE_SCENARIOS:
                raise ValueError("Saved Fake scenario is unavailable")
            return str(scenario)
        input_path = self.artifacts_dir / "episode-inputs" / f"{episode_id}.json"
        if input_path.is_file():
            data = json.loads(input_path.read_text(encoding="utf-8"))
            if data.get("schema_version") != "1.0" or data.get("episode_id") != str(episode_id):
                raise ValueError("Episode input provenance mismatch")
            scenario = data.get("scenario")
        else:
            scenario = None
            for path in (self.artifacts_dir / "experiments").glob("*.json"):
                try:
                    experiment = read_experiment(path)
                except (OSError, ValueError):
                    continue
                if episode_id in experiment.episode_ids:
                    scenario = experiment.config.get("scenario")
                    break
        if scenario not in ALLOWED_FAKE_SCENARIOS:
            raise ValueError("Saved Fake scenario is unavailable")
        return str(scenario)

    def _save_fake_scenario(self, episode_id: UUID, scenario: str) -> None:
        """Persist only public Fake scenario metadata before an Episode starts."""
        source = {"schema_version": "1.0", "episode_id": str(episode_id), "scenario": scenario}
        write_text_atomically(
            self.artifacts_dir / "episode-inputs" / f"{episode_id}.json",
            json.dumps(source, indent=2) + "\n",
        )

    async def rerun_failed_episode(self, episode_id: UUID) -> EpisodeArtifact:
        """Run a failed saved Episode under its exact Agent, Task and RunConfig."""
        source = self.get_episode(episode_id)
        if source is None:
            raise FileNotFoundError("Source Episode not found")
        if (
            source.run_config.environment_version == GRIDWORLD_ENVIRONMENT_VERSION
            and source.agent.model.provider != "fake"
        ):
            raise ValueError("Real GridWorld Episodes do not support rerun")
        if source.run_config.tool_transport == "mcp":
            raise ValueError("Start a new GridWorld MCP run from the workbench")
        if source.evaluation.success:
            raise ValueError("Only failed Episodes may be rerun")
        model = source.agent.model
        if model.provider == "fake":
            scenario = self._saved_fake_scenario(episode_id)
            provider: ModelProvider = (
                GridWorldFakeProvider(scenario=scenario, task_name=source.task.name)
                if source.run_config.environment_version == GRIDWORLD_ENVIRONMENT_VERSION
                else FakeModelProvider(scenario=scenario)
            )
        else:
            await asyncio.to_thread(self._admit_real_model, model.provider, model.model)
            scenario = None
            provider = self._real_provider(model.provider)
        environment, validator, evaluator = self._saved_environment(
            source.task, source.run_config.environment_version, source.agent.tool_set_version
        )
        rerun_id = uuid4()
        if scenario is not None and self._sqlite_store is None:
            self._save_fake_scenario(rerun_id, scenario)
        artifact = await run_checkpointed_episode(
            source.agent,
            source.task,
            source.run_config,
            create_runtime(source.agent, provider, validator),
            environment,
            evaluator,
            self.artifacts_dir,
            fake_scenario=scenario,
            episode_id=rerun_id,
            store=self._episode_store,
        )
        lineage = {
            "schema_version": "1.0",
            "source_episode_id": str(episode_id),
            "rerun_episode_id": str(artifact.episode.episode_id),
            "source_config_hashes": source.config_hashes,
            "created_at": datetime.now(UTC).isoformat(),
        }
        write_text_atomically(
            self.artifacts_dir / "reruns" / f"{artifact.episode.episode_id}.json",
            json.dumps(lineage, indent=2) + "\n",
        )
        return artifact

    async def prepare_experiment(
        self, req: CreateExperimentRequest, *, experiment_id: UUID | None = None
    ) -> ExperimentCheckpoint:
        """Resolve immutable inputs without invoking a model or writing files."""
        if not req.task_ids:
            raise ValueError("Experiment requires at least one task ID")
        resolved_seeds = req.seeds if req.seeds is not None else [req.seed]
        if len(set(resolved_seeds)) != len(resolved_seeds):
            raise ValueError("Experiment seeds must be unique")
        if req.fault_profile != "none" and (
            req.provider != "fake" or req.fault_profile == "mcp_disconnect"
        ):
            raise ValueError("Experiment fault injection supports local Fake ToolLab only")
        if req.max_reference_cost_usd is not None and (
            req.provider != "aihubmix" or reference_price_version(req.model) is None
        ):
            raise ValueError("Reference USD budget requires a priced real model")

        # 1. Load tasks
        tasks = [
            self._with_document_search(
                self._with_fault_profile(
                    self._with_token_budget(self._get_task(tid), req.token_budget),
                    req.fault_profile,
                ),
                req.schema_version == "1.8",
            )
            for tid in req.task_ids
        ]

        # 2. Validate requested model/scenario and configure agents & provider factory
        if req.provider != "fake":
            await asyncio.to_thread(self._admit_real_model, req.provider, req.model)
            base_text = DEFAULT_AIHUBMIX_AGENT.read_text(encoding="utf-8")
            baseline_agent = AgentSpec.model_validate_json(base_text)
            baseline_agent = baseline_agent.model_copy(
                update={
                    "model": baseline_agent.model.model_copy(
                        update={"provider": req.provider, "model": req.model}
                    ),
                    "runtime_strategy": "handwritten",
                }
            )
            recovery_agent = baseline_agent.model_copy(
                update={
                    "id": uuid4(),
                    "name": f"{baseline_agent.name}-recovery",
                    "runtime_strategy": "handwritten_recovery",
                }
            )

            resolved_scenario: str | None = None

        else:
            scenario = req.scenario or "invalid-then-success"
            if scenario == "clean":
                scenario = "success"
            if scenario not in ALLOWED_FAKE_SCENARIOS:
                raise ValueError(f"Scenario '{scenario}' is not in allowed fake scenarios")
            base_text = DEFAULT_FAKE_AGENT.read_text(encoding="utf-8")
            baseline_agent = AgentSpec.model_validate_json(base_text)
            rec_text = DEFAULT_RECOVERY_AGENT.read_text(encoding="utf-8")
            recovery_agent = AgentSpec.model_validate_json(rec_text)

            if req.model:
                baseline_agent = baseline_agent.model_copy(
                    update={"model": baseline_agent.model.model_copy(update={"model": req.model})}
                )
                recovery_agent = recovery_agent.model_copy(
                    update={"model": recovery_agent.model.model_copy(update={"model": req.model})}
                )

            resolved_scenario = scenario

        # 3. Run paired experiment
        baseline_agent = self._agent_with_task_capacity(baseline_agent, tasks)
        recovery_agent = self._agent_with_task_capacity(recovery_agent, tasks)
        baseline_agent = self._agent_with_token_budget(baseline_agent, req.token_budget)
        recovery_agent = self._agent_with_token_budget(recovery_agent, req.token_budget)
        baseline_agent = baseline_agent.model_copy(
            update={"tool_set_version": self._task_tool_version(tasks)}
        )
        recovery_agent = recovery_agent.model_copy(
            update={"tool_set_version": self._task_tool_version(tasks)}
        )
        baseline_agent = self._agent_with_time_budget(baseline_agent, req.max_execution_time_ms)
        recovery_agent = self._agent_with_time_budget(recovery_agent, req.max_execution_time_ms)
        if req.comparison_axis == "runtime_backend":
            # Older requests keep the fixed LangGraph target; 1.10 names it explicitly.
            target: RuntimeBackend = req.runtime_target or "langgraph"
            baseline_agent = baseline_agent.model_copy(
                update={
                    "schema_version": "1.1",
                    "runtime_backend": "handwritten",
                    "runtime_strategy": req.runtime_strategy,
                }
            )
            recovery_agent = baseline_agent.model_copy(
                update={
                    "id": uuid4(),
                    "name": f"{baseline_agent.name}-{target}",
                    "schema_version": _backend_revision(target),
                    "runtime_backend": target,
                }
            )
        else:
            baseline_agent = baseline_agent.model_copy(
                update={
                    "schema_version": _backend_revision(req.runtime_backend),
                    "runtime_backend": req.runtime_backend,
                }
            )
            recovery_agent = recovery_agent.model_copy(
                update={
                    "schema_version": _backend_revision(req.runtime_backend),
                    "runtime_backend": req.runtime_backend,
                }
            )
        if req.context_policy is not None:
            if req.comparison_axis == "memory_ablation":
                baseline_agent = baseline_agent.model_copy(
                    update={
                        "schema_version": "1.2",
                        "runtime_strategy": req.runtime_strategy,
                        "context_policy": ContextPolicy(
                            mode="recent_tool_rounds",
                            max_tool_rounds=req.context_policy.max_tool_rounds,
                        ),
                    }
                )
                recovery_agent = baseline_agent.model_copy(
                    update={
                        "id": uuid4(),
                        "name": f"{baseline_agent.name}-memory",
                        "context_policy": req.context_policy,
                    }
                )
            else:
                baseline_agent = baseline_agent.model_copy(
                    update={
                        "schema_version": "1.2",
                        "context_policy": ContextPolicy(mode="full")
                        if req.comparison_axis == "context_policy"
                        else req.context_policy,
                    }
                )
                if req.comparison_axis == "context_policy":
                    baseline_agent = baseline_agent.model_copy(
                        update={"runtime_strategy": req.runtime_strategy}
                    )
                    recovery_agent = baseline_agent.model_copy(
                        update={
                            "id": uuid4(),
                            "name": f"{baseline_agent.name}-recent-context",
                            "context_policy": req.context_policy,
                        }
                    )
                else:
                    recovery_agent = recovery_agent.model_copy(
                        update={"schema_version": "1.2", "context_policy": req.context_policy}
                    )
        if req.comparison_axis == "planning":
            if any(t.evaluator_config.get("planning_protocol") != "plan-update-v1" for t in tasks):
                raise ValueError("Planning challenge requires planning tasks")
            baseline_agent = baseline_agent.model_copy(
                update={
                    "schema_version": "1.3",
                    "runtime_strategy": req.runtime_strategy,
                    "context_policy": ContextPolicy(mode="full"),
                }
            )
            recovery_agent = baseline_agent.model_copy(
                update={
                    "id": uuid4(),
                    "name": f"{baseline_agent.name}-planning",
                    "planning": PlanningConfig(),
                }
            )
        if req.comparison_axis == "reflection":
            if any(
                t.evaluator_config.get("reflection_protocol") != "no-progress-revision-v1"
                for t in tasks
            ):
                raise ValueError("Reflection challenge requires reflection tasks")
            baseline_agent = baseline_agent.model_copy(
                update={
                    "schema_version": "1.5",
                    "runtime_strategy": "handwritten",
                    "context_policy": ContextPolicy(mode="full"),
                    "planning": None,
                    "reflection": None,
                }
            )
            recovery_agent = baseline_agent.model_copy(
                update={
                    "id": uuid4(),
                    "name": f"{baseline_agent.name}-reflection",
                    "reflection": ReflectionConfig(),
                }
            )
        tasks = [self._with_call_mode(t, req.tool_call_mode) for t in tasks]
        baseline_agent = self._agent_with_call_mode(baseline_agent, req.tool_call_mode)
        recovery_agent = self._agent_with_call_mode(recovery_agent, req.tool_call_mode)
        config_metadata = {
            "provider": req.provider,
            "requested_model": req.model,
            "scenario": resolved_scenario,
            "token_budget": req.token_budget,
            "task_ids": req.task_ids,
            "seed": resolved_seeds[0],
            "seeds": resolved_seeds,
            "repeat_count": req.repeat_count,
            "baseline_strategy": baseline_agent.runtime_strategy,
            "recovery_strategy": recovery_agent.runtime_strategy,
            "baseline_backend": baseline_agent.runtime_backend,
            "recovery_backend": recovery_agent.runtime_backend,
            "comparison_axis": req.comparison_axis,
            "fault_profile": req.fault_profile,
            "max_reference_cost_usd": (
                str(req.max_reference_cost_usd) if req.max_reference_cost_usd is not None else None
            ),
            "reference_price_version": (
                reference_price_version(req.model) if req.provider == "aihubmix" else None
            ),
        }

        if req.max_total_tokens is not None:
            config_metadata["max_total_tokens"] = req.max_total_tokens

        return create_experiment_plan(
            baseline_agent,
            recovery_agent,
            tasks,
            resolved_seeds,
            req.repeat_count,
            req.comparison_axis,
            config_metadata,
            experiment_id,
        )

    async def execute_experiment(
        self, req: CreateExperimentRequest, *, job_id: UUID | None = None
    ) -> ExperimentArtifact:
        """Persist a fixed plan and execute through the same path used by recovery."""
        plan = await self.prepare_experiment(req, experiment_id=job_id)
        if (
            self._load_experiment_plan(plan.experiment_id) is not None
            or self.get_experiment(plan.experiment_id) is not None
        ):
            raise ValueError("Experiment ID already exists")
        self._save_experiment_plan(plan)
        return await self._resume_experiment_once(plan.experiment_id, controlled=job_id is not None)

    def get_experiment(self, experiment_id: UUID) -> ExperimentArtifact | None:
        """Strictly read previously saved ExperimentArtifact from disk without invoking models."""
        target_file = self.artifacts_dir / "experiments" / f"{experiment_id}.json"
        stored = (
            self._sqlite_store.load_experiment_result(experiment_id)
            if self._sqlite_store is not None
            else None
        )
        legacy = read_experiment(target_file) if target_file.is_file() else None
        if stored is not None and legacy is not None and stored != legacy:
            raise ValueError("Experiment storage sources conflict")
        artifact = stored or legacy
        if artifact is None:
            return None
        if artifact.experiment_id != experiment_id:
            raise ValueError("Experiment file ID mismatch")
        if compute_config_hash(artifact.config) != artifact.config_hash:
            raise ValueError("Experiment configuration hash mismatch")
        if artifact.metrics.total_pairs != len(artifact.pairs):
            raise ValueError("Experiment pair count mismatch")
        return artifact

    def experiment_dashboard(self) -> ExperimentDashboardResponse:
        """Summarize saved comparisons without invoking models or mixing score protocols."""
        items: list[ExperimentDashboardItem] = []
        skipped = 0
        ids: set[UUID] = set()
        for path in (self.artifacts_dir / "experiments").glob("*.json"):
            try:
                ids.add(UUID(path.stem))
            except ValueError:
                skipped += 1
        if self._sqlite_store is not None:
            ids.update(self._sqlite_store.experiment_ids())
        for experiment_id in ids:
            try:
                artifact = self.get_experiment(experiment_id)
                if artifact is None:
                    raise ValueError("Experiment disappeared")
                metrics = artifact.metrics
                try:
                    comparison_key = compute_config_hash(fixed_config(artifact))
                except ValueError:
                    comparison_key = None  # Legacy records retain detail access, without trends.
                config = artifact.config
                model = config.get("model")
                model_id = model.get("model") if isinstance(model, dict) else model
                provider = (
                    model.get("provider") if isinstance(model, dict) else config.get("provider")
                )
                items.append(
                    ExperimentDashboardItem(
                        experiment_id=artifact.experiment_id,
                        created_at=artifact.created_at,
                        config_hash=artifact.config_hash,
                        environment_version=str(
                            artifact.config.get("environment_version", "unknown")
                        ),
                        comparison_axis=str(
                            artifact.config.get("comparison_axis", "recovery_policy")
                        ),
                        total_pairs=metrics.total_pairs,
                        baseline_success_rate=metrics.baseline_success_rate,
                        recovery_success_rate=metrics.recovery_success_rate,
                        baseline_total_tokens=metrics.baseline_total_tokens,
                        recovery_total_tokens=metrics.recovery_total_tokens,
                        baseline_avg_duration_ms=metrics.baseline_avg_duration_ms,
                        recovery_avg_duration_ms=metrics.recovery_avg_duration_ms,
                        baseline_total_cost=metrics.baseline_total_cost,
                        recovery_total_cost=metrics.recovery_total_cost,
                        model_id=model_id if isinstance(model_id, str) else None,
                        provider=provider if isinstance(provider, str) else None,
                        task_ids=list(dict.fromkeys(pair.task_id for pair in artifact.pairs)),
                        seeds=config.get("seeds", []),
                        repeat_count=config.get("repeat_count"),
                        scenario=config.get("scenario"),
                        fault_profile=config.get("fault_profile"),
                        comparison_key=comparison_key,
                        baseline_reference_cost=metrics.baseline_total_reference_cost,
                        recovery_reference_cost=metrics.recovery_total_reference_cost,
                        reference_price_version=config.get("reference_price_version"),
                        recovery_backend=_recovery_backend(config),
                    )
                )
            except (OSError, ValueError):
                skipped += 1
        items.sort(key=lambda item: item.created_at, reverse=True)
        return ExperimentDashboardResponse(items=items[:100], skipped_count=skipped)

    def resumable_experiment_ids(self) -> list[UUID]:
        """List only unfinished plans left by an earlier API instance."""
        directory = self.artifacts_dir / "experiments" / "checkpoints"
        result = (
            self._sqlite_store.experiment_plan_ids(before_ns=self._started_ns)
            if self._sqlite_store is not None
            else []
        )
        for path in directory.glob("*.json"):
            try:
                experiment_id = UUID(path.stem)
                if (
                    self._sqlite_store is not None
                    and self._sqlite_store.load_experiment_plan(experiment_id) is not None
                ):
                    raise ValueError("Experiment plan storage sources conflict")
                plan = read_experiment_checkpoint(path)
                if plan.experiment_id != experiment_id:
                    raise ValueError("Experiment plan ID mismatch")
                final_path = self.artifacts_dir / "experiments" / f"{experiment_id}.json"
                if final_path.is_file():
                    read_experiment(final_path)
                    continue
                if (
                    path.stat().st_mtime_ns < self._started_ns
                    and experiment_id not in self._resuming_experiments
                    and self.get_experiment_job(experiment_id) is None
                ):
                    result.append(experiment_id)
            except (ValueError, OSError) as exc:
                raise ValueError("Saved Experiment records are invalid or unavailable") from exc
        checked: list[UUID] = []
        for experiment_id in sorted(set(result)):
            try:
                checked_plan = self._load_experiment_plan(experiment_id)
                if checked_plan is None or checked_plan.experiment_id != experiment_id:
                    raise ValueError("Experiment plan ID mismatch")
                if self.get_experiment(experiment_id) is not None:
                    continue
                if (
                    experiment_id not in self._resuming_experiments
                    and self.get_experiment_job(experiment_id) is None
                ):
                    checked.append(experiment_id)
            except (ValueError, OSError) as exc:
                raise ValueError("Saved Experiment records are invalid or unavailable") from exc
        return checked

    def experiment_progress(self, experiment_id: UUID) -> ExperimentProgressResponse:
        """Inspect frozen local sources without executing or repairing anything."""
        plan = self._load_experiment_plan(experiment_id)
        if plan is None:
            raise FileNotFoundError("Experiment plan does not exist")
        if plan.experiment_id != experiment_id:
            raise ValueError("Experiment plan identity mismatch")
        database_plan = (
            self._sqlite_store.load_experiment_plan(experiment_id)
            if self._sqlite_store is not None
            else None
        )
        store: EpisodeStore = (
            self._sqlite_store
            if database_plan is not None and self._sqlite_store is not None
            else CheckpointStore(self.artifacts_dir / "checkpoints")
        )
        arms: list[ExperimentProgressArm] = []
        runs = [
            (task, seed, repeat)
            for seed in plan.seeds
            for repeat in range(1, plan.repeat_count + 1)
            for task in plan.tasks
        ]
        for index, (task, seed, repeat) in enumerate(runs):
            for arm, agent in (
                ("baseline", plan.baseline_agent),
                ("recovery", plan.recovery_agent),
            ):
                episode_id = uuid5(experiment_id, f"{index}:{arm}")
                row = ExperimentProgressArm(
                    episode_id=episode_id,
                    task_name=task.name,
                    seed=seed,
                    repeat_index=repeat,
                    arm=arm,
                    state="no_saved_record",
                )
                try:
                    artifact = store.load_completed(episode_id)
                    if artifact is not None:
                        expected = {
                            "agent": content_hash(agent),
                            "task": content_hash(task),
                            "run_config": content_hash(artifact.run_config),
                        }
                        if (
                            artifact.agent != agent
                            or artifact.task != task
                            or artifact.run_config.seed != seed
                            or artifact.run_config.environment_version != "tool-lab-m0-v1"
                            or artifact.config_hashes != expected
                            or len({event.event_id for event in artifact.events})
                            != len(artifact.events)
                        ):
                            raise ValueError("Saved result conflicts with plan")
                        row = row.model_copy(
                            update={
                                "state": "completed",
                                "success": artifact.evaluation.success,
                                "termination_reason": artifact.episode.termination_reason,
                                "detail": artifact.episode.detail,
                            }
                        )
                    else:
                        try:
                            saved = store.load_checkpoint(episode_id)
                        except FileNotFoundError:
                            saved = None
                    if artifact is None and saved is not None:
                        if (
                            saved.agent != agent
                            or saved.task != task
                            or saved.run_config.seed != seed
                            or saved.run_config.environment_version != "tool-lab-m0-v1"
                        ):
                            raise ValueError("Saved checkpoint conflicts with plan")
                        row = row.model_copy(update={"state": "checkpoint"})
                except (OSError, ValueError):
                    row = row.model_copy(
                        update={
                            "state": "invalid",
                            "detail": "保存记录损坏或来源不匹配。",
                        }
                    )
                arms.append(row)
        return ExperimentProgressResponse(
            experiment_id=experiment_id,
            comparison_axis=plan.comparison_axis,
            arms=arms,
        )

    async def resume_experiment(self, experiment_id: UUID) -> ExperimentArtifact:
        """Continue the original paired matrix without rerunning completed arms."""
        if self.get_experiment_job(experiment_id) is not None:
            raise ValueError("Use the Experiment job resume endpoint")
        if experiment_id not in self.resumable_experiment_ids():
            raise ValueError("No resumable experiment exists for this API instance")
        return await self._resume_experiment_once(experiment_id)

    async def resume_experiment_job(self, experiment_id: UUID) -> ExperimentArtifact:
        """Continue a deliberately paused or interrupted local job."""
        job = self.get_experiment_job(experiment_id)
        if job is None or job.status not in {"paused", "interrupted", "queued", "running"}:
            raise ValueError("No paused or interrupted job exists")
        if self._load_experiment_plan(experiment_id) is None:
            raise ValueError("Experiment plan is unavailable")
        return await self._resume_experiment_once(experiment_id, controlled=True)

    async def _resume_experiment_once(
        self, experiment_id: UUID, *, controlled: bool = False
    ) -> ExperimentArtifact:
        """Rebuild providers from a validated plan, preserving completed arms."""
        self._resuming_experiments.add(experiment_id)
        try:
            database_plan = (
                self._sqlite_store.load_experiment_plan(experiment_id)
                if self._sqlite_store is not None
                else None
            )
            state = self._load_experiment_plan(experiment_id)
            if state is None:
                raise FileNotFoundError("Experiment plan does not exist")
            if state.experiment_id != experiment_id:
                raise ValueError("Foreign experiment checkpoint")
            model = state.baseline_agent.model
            if model.provider == "fake":
                scenario = state.config_metadata.get("scenario") or "success"
                if scenario not in ALLOWED_FAKE_SCENARIOS:
                    raise ValueError("Unsupported saved Fake scenario")

                def provider_factory() -> ModelProvider:
                    return FakeModelProvider(scenario=scenario)

                def resume_provider_factory(call_count: int) -> ModelProvider:
                    return FakeModelProvider(scenario=scenario, initial_call_count=call_count)

            else:
                saved_price_version = state.config_metadata.get("reference_price_version")
                if saved_price_version is not None and (
                    reference_price_version(model.model) != saved_price_version
                ):
                    raise ValueError("Saved Experiment reference price version changed")
                await asyncio.to_thread(self._admit_real_model, model.provider, model.model)

                def provider_factory() -> ModelProvider:
                    return self._real_provider(model.provider)

                def resume_provider_factory(call_count: int) -> ModelProvider:
                    return self._real_provider(model.provider)

            return await run_experiment(
                baseline_agent=state.baseline_agent,
                recovery_agent=state.recovery_agent,
                tasks=state.tasks,
                provider_factory=provider_factory,
                seeds=state.seeds,
                repeat_count=state.repeat_count,
                artifacts_dir=self.artifacts_dir,
                config_metadata=state.config_metadata,
                comparison_axis=state.comparison_axis,
                checkpoint_state=state,
                resume_provider_factory=resume_provider_factory,
                before_arm=(lambda: self._check_experiment_action(experiment_id))
                if controlled
                else None,
                episode_store=(
                    self._sqlite_store
                    if database_plan is not None and self._sqlite_store is not None
                    else CheckpointStore(self.artifacts_dir / "checkpoints")
                ),
                experiment_store=self._sqlite_store if database_plan is not None else None,
            )
        finally:
            self._resuming_experiments.discard(experiment_id)
