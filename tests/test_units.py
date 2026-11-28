"""Unit tests for the pure parts of dsh-bridge; no MCP, no dsh subprocess.

    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import asyncio
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "server"))

from dsh_bridge.config import ConfigError, Settings, validate_session_id  # noqa: E402
from dsh_bridge.jobs import JobRegistry  # noqa: E402
from dsh_bridge.patch import PatchError, build_patch  # noqa: E402
from dsh_bridge.runner import parse_events  # noqa: E402


class ParseEventsTests(unittest.TestCase):
    def test_projects_every_event_kind(self) -> None:
        stream = "\n".join(
            [
                '{"type":"session","sessionId":"session-1"}',
                '{"type":"text","text":"working"}',
                '{"type":"tool_call","name":"write"}',
                '{"type":"tool_result","name":"write"}',
                '{"type":"status","usage":{"inputTokens":10,"outputTokens":2,"cacheReadTokens":4}}',
                '{"type":"final","text":"done"}',
                "",
            ]
        )
        parsed = parse_events(stream)
        self.assertEqual(parsed.session_id, "session-1")
        self.assertEqual(parsed.final_text, "done")
        self.assertIn("call: write", parsed.tools)
        self.assertEqual(parsed.usage["inputTokens"], 10)
        self.assertEqual(parsed.usage["cacheReadTokens"], 4)

    def test_survives_garbage_lines(self) -> None:
        parsed = parse_events("not json\n\n{\"type\":\"final\",\"text\":\"ok\"}")
        self.assertEqual(parsed.final_text, "ok")
        self.assertEqual(parsed.errors, [])

    def test_error_event_wins_over_empty_text(self) -> None:
        parsed = parse_events('{"type":"error","message":"boom"}')
        self.assertEqual(parsed.summary, "boom")


class BuildPatchTests(unittest.TestCase):
    def test_includes_provider_model_and_preset(self) -> None:
        patch = build_patch("deepseek-flash", "never", provider="my-provider")
        self.assertIn("provider: my-provider", patch)
        self.assertIn("model: deepseek-flash", patch)
        self.assertIn("defaultPreset: bridge-unattended", patch)
        self.assertIn("approval: never", patch)

    def test_rejects_newline_injection(self) -> None:
        with self.assertRaises(PatchError):
            build_patch('flash\n- id: sandbox-policy', "never")

    def test_rejects_control_characters(self) -> None:
        with self.assertRaises(PatchError):
            build_patch("flash\x00", "never")

    def test_quotes_unusual_but_legal_values(self) -> None:
        patch = build_patch("model with space", "never")
        self.assertIn('model: "model with space"', patch)


class SessionIdTests(unittest.TestCase):
    def test_accepts_id_shape(self) -> None:
        self.assertEqual(validate_session_id("session-abc_1.2"), "session-abc_1.2")

    def test_blank_is_none(self) -> None:
        self.assertIsNone(validate_session_id("   "))

    def test_rejects_shell_metacharacters(self) -> None:
        for bad in ("a & del x", "a|b", "a^b", "a%b", "../../etc"):
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                validate_session_id(bad)


class WorkspaceTests(unittest.TestCase):
    def test_accepts_child_of_allowed_root(self) -> None:
        root = Path.cwd().resolve()
        settings = Settings(
            dsh_bin="dsh",
            profile="headless",
            allowed_roots=(root,),
            approval_policy="never",
            default_timeout=600,
            max_wait=120,
            max_concurrency=2,
            model_flash="deepseek-flash",
            model_reasoner="deepseek-v4-pro",
            provider="deepseek-official",
            track_artifacts=True,
        )
        self.assertEqual(settings.resolve_workspace(str(root)), root)

    def test_rejects_outside_root(self) -> None:
        with mock.patch.dict(os.environ, {"DSH_BRIDGE_ALLOWED_ROOTS": str(Path.cwd())}, clear=False):
            settings = Settings.from_env()
        outside = Path.cwd().parent
        with self.assertRaises(ConfigError):
            settings.resolve_workspace(str(outside))

    def test_model_tier_mapping(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "DSH_BRIDGE_MODEL_FLASH": "flash-model",
                "DSH_BRIDGE_MODEL_REASONER": "reasoner-model",
            },
            clear=False,
        ):
            settings = Settings.from_env()
        self.assertEqual(settings.model_for("flash"), "flash-model")
        self.assertEqual(settings.model_for("reasoner"), "reasoner-model")
        self.assertEqual(settings.model_for("custom-id"), "custom-id")


class JobRegistryTests(unittest.TestCase):
    def test_wait_returns_result(self) -> None:
        async def scenario() -> dict:
            registry = JobRegistry(1)

            async def work(_progress):
                return {"status": "success", "summary": "ok"}

            job = registry.submit(workspace=".", task_preview="t", factory=work)
            return await registry.wait(job.id, 5)

        payload = asyncio.run(scenario())
        self.assertEqual(payload["status"], "success")
        self.assertEqual(payload["summary"], "ok")

    def test_cancel_reports_cancelled(self) -> None:
        async def scenario() -> dict:
            registry = JobRegistry(1)

            async def work(_progress):
                await asyncio.sleep(30)
                return {"status": "success"}

            job = registry.submit(workspace=".", task_preview="t", factory=work)
            await asyncio.sleep(0.05)
            return await registry.cancel(job.id)

        payload = asyncio.run(scenario())
        self.assertTrue(payload["cancelled"])

    def test_cancel_after_finish_is_not_a_cancellation(self) -> None:
        async def scenario() -> dict:
            registry = JobRegistry(1)

            async def work(_progress):
                return {"status": "success"}

            job = registry.submit(workspace=".", task_preview="t", factory=work)
            await registry.wait(job.id, 5)
            return await registry.cancel(job.id)

        payload = asyncio.run(scenario())
        self.assertFalse(payload["cancelled"])
        self.assertEqual(payload["status"], "success")

    def test_progress_is_reported_while_running(self) -> None:
        async def scenario() -> dict:
            registry = JobRegistry(1)
            started = asyncio.Event()

            async def work(progress):
                progress({"tool_events": ["call: write"], "elapsed_sec": 1.0})
                started.set()
                await asyncio.sleep(0.5)
                return {"status": "success"}

            job = registry.submit(workspace=".", task_preview="t", factory=work)
            await started.wait()
            snapshot = await registry.wait(job.id, 0)
            await registry.wait(job.id, 5)
            return snapshot

        snapshot = asyncio.run(scenario())
        self.assertIn("progress", snapshot)
        self.assertEqual(snapshot["progress"]["tool_events"], ["call: write"])


if __name__ == "__main__":
    unittest.main()
