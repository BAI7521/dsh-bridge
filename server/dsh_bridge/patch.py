"""Generate the loader patch layer passed to ``dsh --patch``.

Every scalar that reaches YAML goes through :func:`_scalar`, which rejects control
characters (a newline would let a caller inject extra patch entries) and always
quotes the value.
"""

from __future__ import annotations

import re

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_PLAIN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/@-]*$")


class PatchError(ValueError):
    """A value cannot be represented safely in the generated patch layer."""


def _scalar(name: str, value: str) -> str:
    """Return a YAML scalar for ``value``, refusing anything that could break out."""
    text = str(value).strip()
    if not text:
        raise PatchError(f"{name} must not be empty")
    if _CONTROL.search(text):
        raise PatchError(f"{name} must not contain control characters or newlines")
    if "\n" in text or "\r" in text:
        raise PatchError(f"{name} must not contain newlines")
    if _PLAIN.match(text):
        return text
    escaped = text.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def build_patch(
    model: str,
    approval_policy: str,
    sandbox: str = "workspace-write",
    provider: str = "deepseek-official",
) -> str:
    """Return a YAML patch list selecting provider, model, permission preset and approval.

    ``defaultPreset`` must name a preset whose knobs match the composed defaults,
    otherwise ``@deepseek-ai/dsh-permission-presets`` fails to activate and logs
    ``permission: composed sandbox and approval defaults match no preset``.
    Declaring the bundle here keeps that service healthy on an unattended run.
    """
    preset = "bridge-unattended"
    lines = [
        "- id: agent-default-model",
        "  config:",
        f"    provider: {_scalar('provider', provider)}",
        f"    model: {_scalar('model', model)}",
        "- id: permission",
        "  config:",
        "    presets:",
        f"      {preset}:",
        f"        sandbox: {_scalar('sandbox', sandbox)}",
        f"        approval: {_scalar('approval policy', approval_policy)}",
        f"    defaultPreset: {preset}",
        "- id: approval",
        "  config:",
        f"    policy: {_scalar('approval policy', approval_policy)}",
        "",
    ]
    return "\n".join(lines)
