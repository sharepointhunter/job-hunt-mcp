"""Hot reload for local use: pick up code edits without restarting Claude Desktop.

On (stdio transport only), every audited tool call first checks whether any logic module changed on disk
and, if so, reloads the logic modules in dependency order. server.py uses them as `hitl.run_plan`,
`sources.search` etc., so the reloaded code is used straight away.

What still needs a restart: server.py (tool names, arguments, descriptions), models.py, config.py,
store.py and .env, because the MCP client caches the tool list and these define shared state/types.
A new or changed tool also needs a new chat, since a chat keeps the tool list it started with.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

PACKAGE = "jobhunt"
# dependency order: a module is reloaded after everything it imports names from
ORDER = ["guardrails", "filters", "sources", "freshness", "fetch", "llm", "ats", "companies", "hitl"]

enabled = False
_mtimes: dict[str, float] = {}


def _modules():
    for name in ORDER:
        if mod := sys.modules.get(f"{PACKAGE}.{name}"):
            yield name, mod, Path(mod.__file__).stat().st_mtime


def enable() -> None:
    global enabled
    enabled = True
    _mtimes.update({name: mtime for name, _, mtime in _modules()})


def reload_changed() -> list[str]:
    """Reload all logic modules if any of them changed. Returns the names of the changed modules."""
    if not enabled:
        return []
    current = list(_modules())
    changed = [name for name, _, mtime in current if _mtimes.get(name) != mtime]
    if not changed:
        return []
    for _, mod, _ in current:  # reload all, in order, so names imported with `from .x import y` stay in sync
        importlib.reload(mod)  # a syntax error raises here; mtimes are not saved, so the next call retries
    _mtimes.update({name: mtime for name, _, mtime in current})
    print(f"[job-hunt] reloaded after edits to: {', '.join(changed)}", file=sys.stderr)
    return changed
