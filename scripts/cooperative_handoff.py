"""Run, compare or replay the cold-chain single/team fixture."""

import argparse
import asyncio
import json
from pathlib import Path
from typing import cast
from uuid import uuid4

from pydantic import JsonValue

from packages.application.cooperative_handoff import (
    BUDGET,
    DEEPSEEK_MODEL,
    CooperativeRun,
    Turn,
    read_run,
    replay,
    run_cooperative,
    save_run,
)
from packages.application.cooperative_substitution import (
    SubstitutionRun,
    SubstitutionTurn,
    read_substitution_run,
    replay_substitution,
    run_substitution,
    save_substitution_run,
)
from packages.application.trace import write_text_atomically
from packages.domain.ports import ModelProvider
from packages.environments.cold_chain import ROLES, TASK, AllowedView, Mode, Role
from packages.environments.cold_chain_substitution import TASK as SUBSTITUTION_TASK
from packages.providers.deepseek import SINGLE_ACTION_PROTOCOL, DeepSeekModelProvider

TASK_CHOICES = (TASK.name, SUBSTITUTION_TASK.name)


def _load_saved_run(path: Path) -> CooperativeRun | SubstitutionRun:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, dict) and raw.get("task_id") == SUBSTITUTION_TASK.name:
        return read_substitution_run(path)
    return read_run(path)


def compare_saved_runs(single_path: Path, team_path: Path) -> dict[str, JsonValue]:
    """Compare two validated, independent results using their saved metrics."""
    single = _load_saved_run(single_path)
    team = _load_saved_run(team_path)
    if single.mode != "single" or team.mode != "team" or single.run_id == team.run_id:
        raise ValueError("Expected distinct saved single and team runs in that order")
    if (
        single.schema_version,
        single.task_id,
        single.seed,
        single.suite,
        single.runtime,
        single.action_protocol,
        single.model,
        single.budget,
        single.total_token_budget,
    ) != (
        team.schema_version,
        team.task_id,
        team.seed,
        team.suite,
        team.runtime,
        team.action_protocol,
        team.model,
        team.budget,
        team.total_token_budget,
    ):
        raise ValueError("Saved runs have different frozen settings")

    left, right = single.summary(), team.summary()
    keys = (
        "model_calls",
        "tool_proposals",
        "messages_delivered",
        "illegal_actions",
        "duration_ms",
        "reported_input_tokens",
        "reported_output_tokens",
    )
    delta: dict[str, JsonValue] = {}
    for key in keys:
        before, after = left[key], right[key]
        complete = not key.endswith("_tokens") or (
            left["usage_complete"] is True and right["usage_complete"] is True
        )
        delta[key] = (
            after - before if complete and type(before) is int and type(after) is int else None
        )
    return {
        "task": single.task_id,
        "seed": single.seed,
        "model": single.model.model,
        "runtime": single.runtime,
        "action_protocol": single.action_protocol,
        "usage_simulated": left["usage_simulated"],
        "single": {"run_id": str(single.run_id), "path": str(single_path.resolve()), **left},
        "team": {"run_id": str(team.run_id), "path": str(team_path.resolve()), **right},
        "team_minus_single": delta,
    }


async def run_deepseek_pair(directory: Path, *, task_name: str = TASK.name) -> dict[str, JsonValue]:
    """Run one new, non-resumable pilot with a durable marker before each paid request."""
    if task_name not in TASK_CHOICES:
        raise ValueError(f"Unsupported cold-chain task: {task_name}")
    active_task = SUBSTITUTION_TASK if task_name == SUBSTITUTION_TASK.name else TASK
    modes: tuple[Mode, Mode] = ("single", "team")
    comparison_id = str(uuid4())
    run_ids = {mode: uuid4() for mode in modes}
    directory.mkdir(parents=True, exist_ok=False)

    def save_json(path: Path, value: dict[str, JsonValue]) -> None:
        write_text_atomically(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")

    plan: dict[str, JsonValue] = {
        "schema_version": "1.2",
        "comparison_id": comparison_id,
        "task": active_task.name,
        "seed": 1,
        "runtime": "fixed-turn-deepseek-v1",
        "action_protocol": SINGLE_ACTION_PROTOCOL,
        "mode_order": list(modes),
        "run_ids": {mode: str(run_id) for mode, run_id in run_ids.items()},
        "model": DEEPSEEK_MODEL.model_dump(mode="json"),
        "budget_per_arm": BUDGET.model_dump(mode="json"),
        "total_token_budget_per_arm": active_task.token_budget,
        "request_timeout_seconds": 30,
        "billing_currency": "USD",
    }
    save_json(directory / "plan.json", plan)

    # A missing frontier under an existing plan means the arm never started.
    async def run_arm(mode: Mode) -> Path:
        run_id = run_ids[mode]
        frontier = directory / f"{mode}-progress.json"
        turns: list[JsonValue] = []
        state: dict[str, JsonValue] = {
            "schema_version": "1.2",
            "comparison_id": comparison_id,
            "run_id": str(run_id),
            "mode": mode,
            "action_protocol": SINGLE_ACTION_PROTOCOL,
            "pending_request": None,
            "confirmed_turns": turns,
            "duration_ms": 0,
            "status": "running",
        }

        async def start(round_number: int, role: Role) -> None:
            state["pending_request"] = {"round": round_number, "actor": role, "usage": None}
            save_json(frontier, state)

        async def confirm(turn: Turn | SubstitutionTurn, duration_ms: int) -> None:
            turns.append(turn.model_dump(mode="json"))
            state.update(pending_request=None, duration_ms=duration_ms)
            save_json(frontier, state)

        providers: dict[Role, ModelProvider] = {
            role: DeepSeekModelProvider(single_action_json=True, timeout=30.0)
            for role in ROLES[mode]
        }
        if task_name == SUBSTITUTION_TASK.name:
            sub_run = await run_substitution(
                mode,
                providers=providers,
                run_id=run_id,
                model=DEEPSEEK_MODEL,
                action_protocol=SINGLE_ACTION_PROTOCOL,
                on_request=start,
                on_turn=confirm,
            )
            path = save_substitution_run(sub_run, directory)
            duration_ms = sub_run.duration_ms
        else:
            run = await run_cooperative(
                mode,
                providers=providers,
                run_id=run_id,
                model=DEEPSEEK_MODEL,
                action_protocol=SINGLE_ACTION_PROTOCOL,
                on_request=start,
                on_turn=confirm,
            )
            path = save_run(run, directory)
            duration_ms = run.duration_ms
        state.update(status="completed", duration_ms=duration_ms)
        save_json(frontier, state)
        return path

    single_path = await run_arm("single")
    single = _load_saved_run(single_path)
    if single.summary()["usage_complete"] is True:
        result = compare_saved_runs(single_path, await run_arm("team"))
    else:
        result = {
            "task": active_task.name,
            "seed": 1,
            "model": DEEPSEEK_MODEL.model,
            "runtime": single.runtime,
            "action_protocol": SINGLE_ACTION_PROTOCOL,
            "usage_simulated": False,
            "single": {
                "run_id": str(single.run_id),
                "path": str(single_path.resolve()),
                **single.summary(),
            },
            "team": {"run_id": str(run_ids["team"]), "status": "not_started"},
            "team_minus_single": None,
        }
    result.update(comparison_id=comparison_id, actual_cost_usd=None)
    save_json(directory / "comparison.json", result)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="Run the Fake fixture and save the result")
    run.add_argument("--mode", choices=("single", "team"), required=True)
    run.add_argument("--task", choices=TASK_CHOICES, default=TASK.name)
    demo = commands.add_parser("demo", help="Run the Fake team and export a standalone 2D replay")
    pair = commands.add_parser("pair", help="Run one fixed Fake comparison and save both runs")
    pair.add_argument("--task", choices=TASK_CHOICES, default=TASK.name)
    real_pair = commands.add_parser(
        "deepseek-pair", help="Run one paid DeepSeek comparison in a new directory"
    )
    real_pair.add_argument("--artifacts-dir", type=Path, required=True)
    real_pair.add_argument("--task", choices=TASK_CHOICES, default=TASK.name)
    for command in (run, demo, pair):
        command.add_argument(
            "--artifacts-dir", type=Path, default=Path("artifacts/cooperative-handoff")
        )
    compare = commands.add_parser("compare", help="Compare two saved runs without executing them")
    compare.add_argument("single_path", type=Path)
    compare.add_argument("team_path", type=Path)
    saved = commands.add_parser("replay", help="Read a saved run without executing it")
    saved.add_argument("path", type=Path)
    saved.add_argument(
        "--view", choices=("observer", "single", "coordinator", "specialist"), default="observer"
    )
    saved.add_argument("--through-turn", type=int)
    args = parser.parse_args()

    try:
        if args.command == "deepseek-pair":
            output = asyncio.run(run_deepseek_pair(args.artifacts_dir, task_name=args.task))
        elif args.command == "pair":
            if args.task == SUBSTITUTION_TASK.name:
                single_path = save_substitution_run(
                    asyncio.run(run_substitution("single")), args.artifacts_dir
                )
                team_path = save_substitution_run(
                    asyncio.run(run_substitution("team")), args.artifacts_dir
                )
            else:
                single_path = save_run(asyncio.run(run_cooperative("single")), args.artifacts_dir)
                team_path = save_run(asyncio.run(run_cooperative("team")), args.artifacts_dir)
            output = compare_saved_runs(single_path, team_path)
        elif args.command == "compare":
            output = compare_saved_runs(args.single_path, args.team_path)
        elif args.command == "run" and args.task == SUBSTITUTION_TASK.name:
            sub_artifact = asyncio.run(run_substitution(cast(Mode, args.mode)))
            path = save_substitution_run(sub_artifact, args.artifacts_dir)
            output = {
                "path": str(path.resolve()),
                "mode": sub_artifact.mode,
                **sub_artifact.summary(),
            }
        elif args.command in ("run", "demo"):
            mode: Mode = "team" if args.command == "demo" else cast(Mode, args.mode)
            artifact = asyncio.run(run_cooperative(mode))
            path = save_run(artifact, args.artifacts_dir)
            output = {"path": str(path.resolve()), "mode": artifact.mode, **artifact.summary()}
            if args.command == "demo":
                page = (
                    Path(__file__)
                    .with_name("cooperative_handoff_demo.html")
                    .read_text(encoding="utf-8")
                )
                trace = json.dumps(replay(artifact), ensure_ascii=False).replace("<", r"\u003c")
                preview = path.with_name("index.html")
                write_text_atomically(preview, page.replace("__HANDOFF_TRACE__", trace, 1))
                output["preview"] = str(preview.resolve())
        else:
            loaded = _load_saved_run(args.path)
            if isinstance(loaded, SubstitutionRun):
                output = replay_substitution(
                    loaded, cast(AllowedView, args.view), args.through_turn
                )
            else:
                output = replay(loaded, cast(AllowedView, args.view), args.through_turn)
    except (ValueError, OSError) as error:
        parser.exit(2, f"Cold-chain run refused: {error}\n")
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
