"""The run log: one JSON object per line, written as each step happens, for review and for training data.

Every record carries ``schema`` and ``session``. Kinds:

* ``session``: project, target, settings and the original project's file hashes.
* ``attempt``: what was built (attempt directory and file hashes), who chose the change (``actor``:
  ``rules`` or ``mcp``), the change itself (rule, rationale, edits, diff), and the result summary
  (exit code, failed checks with messages, timing per corner, size, tool error codes).
* ``decision``: the policy's next action or its stop, with the reason.
* ``tool``: an MCP tool call, its arguments and a short result.
* ``end``: the outcome and the best attempt.

A record never holds file contents beyond the diff, so a log can be shared without the PDK or the run trees.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

SCHEMA = "chipflow.agent.log/1"


class RunLog:
    def __init__(self, path: Path | None, session: str):
        self.path = Path(path) if path else None
        self.session = session
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)

    def write(self, kind: str, **fields: Any) -> dict:
        record = {"schema": SCHEMA, "session": self.session, "kind": kind,
                  "time": datetime.now(timezone.utc).isoformat(timespec="seconds"), **fields}
        if self.path:
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, default=str, sort_keys=True) + "\n")
        return record


def read_log(path: Path) -> list[dict]:
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]
