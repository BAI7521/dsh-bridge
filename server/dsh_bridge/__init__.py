"""dsh-bridge: expose DeepSeek Harness (dsh) as an MCP worker for a Gemini host."""

from .config import ConfigError, Settings, validate_session_id
from .patch import PatchError, build_patch
from .runner import parse_events, run_task

__all__ = [
    "ConfigError",
    "PatchError",
    "Settings",
    "build_patch",
    "parse_events",
    "run_task",
    "validate_session_id",
]
__version__ = "0.1.3"
