"""Smoke test: talk to the bridge over real MCP stdio, exactly like Antigravity would.

    python tests/smoke.py              # handshake + dsh_health
    python tests/smoke.py --run        # additionally delegate one tiny task
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parent.parent
SERVER_DIR = ROOT / "server"


def _python() -> str:
    """The interpreter running the server: pass DSH_BRIDGE_PYTHON to use the installed venv.

    Keep this outside DSH's workspace: executables inside the workspace are confined
    to it, so a venv there cannot write ~/.dsh and dsh fails to compose its profile.
    """
    configured = os.environ.get("DSH_BRIDGE_PYTHON", "").strip()
    if configured and Path(configured).is_file():
        return configured
    return sys.executable


async def main(run_task: bool) -> int:
    env = os.environ.copy()
    env.setdefault("DSH_BRIDGE_ALLOWED_ROOTS", os.environ.get("DSH_BRIDGE_ALLOWED_ROOTS", str(ROOT)))
    env.setdefault("DSH_BRIDGE_MAX_WAIT", "60")
    env.setdefault("DSH_BRIDGE_PROFILE", "headless")
    env["PYTHONPATH"] = str(SERVER_DIR)

    params = StdioServerParameters(
        command=_python(),
        args=["-m", "dsh_bridge.server"],
        env=env,
        cwd=str(SERVER_DIR),
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await asyncio.wait_for(session.initialize(), timeout=30)
            tools = await asyncio.wait_for(session.list_tools(), timeout=30)
            names = sorted(tool.name for tool in tools.tools)
            print("tools:", names)

            health = await asyncio.wait_for(
                session.call_tool("dsh_health", {}), timeout=120
            )
            print("dsh_health:", _payload(health))
            if not _payload(health).get("available"):
                print("FAIL: dsh is not usable")
                return 1

            if not run_task:
                print("PASS (health only)")
                return 0

            # Bad arguments must fail synchronously, without queueing a job.
            bad = _payload(
                await asyncio.wait_for(
                    session.call_tool(
                        "dsh_run", {"task": "x", "session_id": "a & del /f"}
                    ),
                    timeout=60,
                )
            )
            jobs = _payload(await asyncio.wait_for(session.call_tool("dsh_job", {}), timeout=60))
            if bad.get("status") != "error" or jobs.get("jobs"):
                print("FAIL: invalid session_id was not rejected cheaply:", bad, jobs)
                return 1
            print("fast-fail: ok")

            result = await asyncio.wait_for(
                session.call_tool(
                    "dsh_run",
                    {
                        "task": "Reply with exactly: BRIDGE-OK",
                        "wait_sec": 60,
                        "timeout_sec": 180,
                    },
                ),
                timeout=240,
            )
            payload = _payload(result)
            print("dsh_run:", payload)
            if payload.get("status") != "success":
                print("FAIL: dsh_run did not succeed")
                return 1
            print("PASS (task delegated)")
            return 0


def _payload(result) -> dict:
    for item in getattr(result, "content", []) or []:
        text = getattr(item, "text", "")
        if text:
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return {"text": text}
    return {}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", action="store_true", help="also delegate one tiny task")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(main(args.run)))
