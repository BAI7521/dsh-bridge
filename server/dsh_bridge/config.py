"""Environment configuration and the workspace whitelist.

Bridge-only knobs use the ``DSH_BRIDGE_`` prefix on purpose: ``DSH_PROFILE`` and
``DSH_HOME`` are read by dsh itself, so reusing the bare names would make the
bridge inherit whatever the launching shell happens to have set.

Values are read from the server process environment, which the MCP host fixes at
launch: changing ``mcp_config.json`` needs a host restart to take effect.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

DEFAULT_FLASH = "deepseek-flash"
DEFAULT_REASONER = "deepseek-v4-pro"
DEFAULT_PROVIDER = "deepseek-official"
APPROVAL_POLICIES = ("never", "ask")
SESSION_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class ConfigError(RuntimeError):
    """The bridge cannot honour a request safely."""


def _env(name: str, default: str) -> str:
    return os.environ.get(name, "").strip() or default


def _env_int(name: str, default: int, *, minimum: int = 0) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as error:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from error
    if value < minimum:
        raise ConfigError(f"{name} must be >= {minimum}, got {value}")
    return value


def _env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw not in {"0", "false", "no", "off"}


@dataclass(frozen=True)
class Settings:
    """Resolved bridge settings; rebuilt per tool call."""

    dsh_bin: str
    profile: str
    allowed_roots: tuple[Path, ...]
    approval_policy: str
    default_timeout: int
    max_wait: int
    max_concurrency: int
    model_flash: str
    model_reasoner: str
    provider: str
    track_artifacts: bool

    @classmethod
    def from_env(cls) -> "Settings":
        raw_roots = os.environ.get("DSH_BRIDGE_ALLOWED_ROOTS", "").strip()
        roots = tuple(
            Path(part.strip()).expanduser().resolve()
            for part in raw_roots.split(";")
            if part.strip()
        )
        if not roots:
            roots = (Path.cwd().resolve(),)

        approval = _env("DSH_BRIDGE_APPROVAL_POLICY", "never").lower()
        if approval not in APPROVAL_POLICIES:
            raise ConfigError(
                "DSH_BRIDGE_APPROVAL_POLICY must be one of " + ", ".join(APPROVAL_POLICIES)
            )

        return cls(
            dsh_bin=_env("DSH_BIN", "dsh"),
            profile=_env("DSH_BRIDGE_PROFILE", "headless"),
            allowed_roots=roots,
            approval_policy=approval,
            default_timeout=_env_int("DSH_BRIDGE_DEFAULT_TIMEOUT", 600, minimum=10),
            max_wait=_env_int("DSH_BRIDGE_MAX_WAIT", 120, minimum=0),
            max_concurrency=max(1, _env_int("DSH_BRIDGE_MAX_CONCURRENCY", 2, minimum=1)),
            model_flash=_env("DSH_BRIDGE_MODEL_FLASH", DEFAULT_FLASH),
            model_reasoner=_env("DSH_BRIDGE_MODEL_REASONER", DEFAULT_REASONER),
            provider=_env("DSH_BRIDGE_PROVIDER", DEFAULT_PROVIDER),
            track_artifacts=_env_flag("DSH_BRIDGE_TRACK_ARTIFACTS", True),
        )

    def model_for(self, tier: str) -> str:
        """Map a tier name to a model id; ``flash``/``reasoner`` plus exact ids are accepted."""
        key = (tier or "flash").strip().lower()
        if key in {"flash", "fast", "default"}:
            return self.model_flash
        if key in {"reasoner", "reasoning", "pro", "deep"}:
            return self.model_reasoner
        return tier.strip()

    def resolve_workspace(self, workspace_dir: str | None) -> Path:
        """Return the workspace to run in, refusing anything outside the whitelist."""
        candidate = Path(workspace_dir).expanduser() if workspace_dir else self.allowed_roots[0]
        resolved = candidate.resolve()
        for root in self.allowed_roots:
            if resolved == root or resolved.is_relative_to(root):
                break
        else:
            allowed = "; ".join(str(root) for root in self.allowed_roots)
            raise ConfigError(
                f"workspace_dir {str(resolved)!r} is outside DSH_BRIDGE_ALLOWED_ROOTS ({allowed})"
            )
        if not resolved.is_dir():
            raise ConfigError(f"workspace_dir {str(resolved)!r} is not a directory")
        return resolved


def validate_session_id(session_id: str | None) -> str | None:
    """Session ids reach cmd.exe, so only id-shaped values are accepted."""
    if session_id is None or not session_id.strip():
        return None
    text = session_id.strip()
    if not SESSION_ID_PATTERN.match(text):
        raise ConfigError(
            "session_id must match " + SESSION_ID_PATTERN.pattern.replace("^", "").replace("$", "")
        )
    return text


def profile_dir(profile: str) -> Path:
    """`~/.dsh/profiles/<profile>` is what `dsh --profile <name>` composes."""
    home = os.environ.get("DSH_HOME", "").strip()
    base = Path(home).expanduser() if home else Path.home() / ".dsh"
    return base / "profiles" / profile
