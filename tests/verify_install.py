"""Verify an *installed* plugin the way the host launches it.

Reads ~/.gemini/config/plugins/dsh-bridge/mcp_config.json, spawns exactly the
command/args/env recorded there, then calls dsh_health (and optionally one tiny
task). Use it after install.ps1 to confirm the host will get a working server.

    python tests/verify_install.py
    python tests/verify_install.py --run
    python tests/verify_install.py --config <path to mcp_config.json>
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

DEFAULT_CONFIG = Path.home() / ".gemini" / "config" / "plugins" / "dsh-bridge" / "mcp_config.json"


def load_server(path: Path) -> tuple[Path, list[str], dict[str, str]]:
    raw = path.read_text(encoding="utf-8-sig")
    data = json.loads(raw)
    entry = data["mcpServers"]["dsh-bridge"]
    env = {str(k): str(v) for k, v in (entry.get("env") or {}).items()}
    merged = os.environ.copy()
    merged.update(env)
    return Path(entry["command"]), [str(a) for a in entry.get("args") or []], merged


async def main(config: Path, run_task: bool) -> int:
    if not config.is_file():
        print(f"FAIL: {config} not found - run install.ps1 first")
        return 1

    command, args, env = load_server(config)
    print(f"config : {config}")
    print(f"command: {command} {' '.join(args)}")
    print(f"roots  : {env.get('DSH_BRIDGE_ALLOWED_ROOTS')}")
    if not command.is_file():
        print(f"FAIL: interpreter {command} does not exist")
        return 1

    params = StdioServerParameters(command=str(command), args=args, env=env)
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await asyncio.wait_for(session.initialize(), timeout=60)
            tools = await asyncio.wait_for(session.list_tools(), timeout=30)
            names = sorted(tool.name for tool in tools.tools)
            print("tools  :", names)
            if names != ["dsh_health", "dsh_job", "dsh_run"]:
                print("FAIL: unexpected tool set")
                return 1

            health = _payload(await asyncio.wait_for(session.call_tool("dsh_health", {}), timeout=180))
            print("health :", json.dumps(health, ensure_ascii=False))
            if not health.get("available"):
                print("FAIL: dsh_health reports unavailable")
                return 1
            if not (health.get("profile_writable") or {}).get("ok"):
                print("FAIL: profile is not writable; dsh will fail with EPERM")
                return 1

            if not run_task:
                print("PASS (installed server answers, health available)")
                return 0

            result = _payload(
                await asyncio.wait_for(
                    session.call_tool(
                        "dsh_run",
                        {"task": "Reply with exactly: BRIDGE-OK", "wait_sec": 60, "timeout_sec": 180},
                    ),
                    timeout=240,
                )
            )
            print("run    :", json.dumps(result, ensure_ascii=False))
            if result.get("status") != "success":
                print("FAIL: delegated task did not succeed")
                return 1
            print("PASS (installed server delegated a task)")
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
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--run", action="store_true", help="also delegate one tiny task")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(main(args.config, args.run)))
