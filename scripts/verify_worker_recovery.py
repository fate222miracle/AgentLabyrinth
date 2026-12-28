"""Exercise a queued Fake request across a restart of the isolated ADR-065 lab only."""

import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4

import httpx

PROJECT = "agentlabyrinth-queue-lab"
ENDPOINT = "/api/v1/episodes/stream"


def compose(*args: str) -> str:
    result = subprocess.run(
        [
            "docker",
            "compose",
            "--env-file",
            ".env.example",
            "-p",
            PROJECT,
            "-f",
            "compose.worker.yaml",
            "-f",
            "compose.queue.yaml",
            *args,
        ],
        cwd=Path(__file__).resolve().parents[1],
        check=True,
        stdout=subprocess.PIPE,
        text=True,
        timeout=45,
    )
    return result.stdout.strip()


def queued() -> int:
    return int(compose("exec", "-T", "queue", "redis-cli", "XLEN", "tutorial:v1"))


def completed(response: httpx.Response) -> tuple[str, list[str]]:
    response.raise_for_status()
    ids = []
    kind = ""
    for line in response.text.splitlines():
        if line.startswith("event: "):
            kind = line[7:]
        elif line.startswith("data: "):
            data = json.loads(line[6:])
            if kind == "trace":
                ids.append(data["event_id"])
            elif kind == "complete":
                result = data["artifact"]
                if (
                    result["evaluation"]["success"]
                    and len(ids) == 59
                    and ids == [e["event_id"] for e in result["events"]]
                ):
                    return result["episode"]["episode_id"], ids
                break
            else:
                break
    raise RuntimeError("Incomplete or inconsistent tutorial")


def main() -> None:
    payload = dict(
        request_id=str(uuid4()),
        schema_version="1.3",
        suite="gridworld",
        task_id="key-door-001-v1",
        provider="fake",
        model="fake-model",
        scenario="success",
        tool_transport="local",
    )
    with httpx.Client(base_url="http://127.0.0.1:4176", timeout=75, trust_env=False) as client:
        meta = client.get("/api/v1/meta").raise_for_status()
        if (
            meta.headers.get("x-worker-lab") != "queue"
            or compose("port", "api", "4173") != "127.0.0.1:4176"
            or not compose("ps", "--status", "running", "-q", "gridworker")
            or queued()
        ):
            raise RuntimeError("Requires the idle local queue lab on 4176")
        with ThreadPoolExecutor(max_workers=1) as pool:
            try:
                compose("stop", "gridworker")
                first = pool.submit(client.post, ENDPOINT, json=payload)
                until = monotonic() + 10
                while queued() == 0 and monotonic() < until:
                    sleep(0.3)
                if queued() != 1:
                    raise RuntimeError("Expected one queued request")
                compose("restart", "queue")
            finally:
                compose("start", "gridworker")
            original = completed(first.result())
        if completed(client.post(ENDPOINT, json=payload)) != original:
            raise RuntimeError("Duplicate request created a different run")
        conflict = client.post(ENDPOINT, json={**payload, "max_steps": 16}).raise_for_status()
        if (
            "event: error" not in conflict.text
            or "VALIDATION_ERROR" not in conflict.text
            or "event: trace" in conflict.text
            or "event: complete" in conflict.text
        ):
            raise RuntimeError("Changed payload was not rejected")
        pending = compose("exec", "-T", "queue", "redis-cli", "XPENDING", "tutorial:v1", "players")
        if int(pending.splitlines()[0]) or queued():
            raise RuntimeError("Queue not drained")
        print("Recovered and deduplicated", original[0], "events", len(original[1]))


if __name__ == "__main__":
    main()
