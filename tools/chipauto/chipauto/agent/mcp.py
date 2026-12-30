"""``chipauto mcp``: a Model Context Protocol server over stdio, so an AI client can run the flow.

The client gets tools to design a new chip from a description (interview, spec, draft project), list
projects, build, read results and evidence, run the rule-based fix loop, and change an attempt copy of a
project. Any MCP client works: Claude Code, Codex CLI, Cursor, OpenCode, Gemini CLI and others. Guards, enforced here and not left to the client:

* files are read only inside ``--root``;
* files are written only inside attempt copies this server created, or in ``rtl/`` and ``tb/`` of a draft
  project made from a spec (``create_project``; see :mod:`chipauto.guide`), never elsewhere in a project;
* an attempt cannot change the specification (clock, reset, I/O, technology, tests or testbenches) unless the
  server was started with ``--allow-spec-changes``; a build of such an attempt is refused;
* the only command run is ``chipauto build`` on an attempt or a project.

Every call is written to the run log (``--log``), with the build summaries, for review and as training data.
Messages are newline-delimited JSON-RPC 2.0, as the MCP stdio transport specifies.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
from typing import Any, Callable, TextIO
import uuid

from chipauto import __version__

from .log import RunLog
from chipauto import guide
from chipauto.targets.librelane.pdks import PROCESSES

from .loop import build as run_build, newest_run, run_agent
from .policy import Action, decide
from .summary import summarize
from .workspace import Workspace, WorkspaceError, describe_project, read_toml

PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
WRITABLE = ("chip.toml", "pads.toml", "rtl/", "tb/")
MAX_READ = 200_000


class ToolError(Exception):
    pass


def _schema(properties: dict[str, Any], required: list[str]) -> dict:
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


_PATH = {"type": "string", "description": "path relative to the server root, or absolute inside it"}

TOOLS = [
    {"name": "list_projects", "description": "List ChipAuto projects (directories with chip.toml) under the root.",
     "inputSchema": _schema({}, [])},
    {"name": "describe_project", "description": "Target, top module, files and the specification (clock, reset, I/O, "
     "tests) of a project or attempt. The specification is what an attempt may not change.",
     "inputSchema": _schema({"project": _PATH}, ["project"])},
    {"name": "build", "description": "Run chipauto build on a project or attempt and return a summary: exit code "
     "(0 pass, 1 design failure, 2 not run), failed checks with messages, timing per corner, size and tool error "
     "codes. Takes one to several minutes.", "inputSchema": _schema({"project": _PATH}, ["project"])},
    {"name": "report", "description": "The full report of the newest run of a project or attempt, or of a run directory.",
     "inputSchema": _schema({"path": _PATH, "format": {"type": "string", "enum": ["text", "markdown"]}}, ["path"])},
    {"name": "read_file", "description": "Read a text file under the root: RTL, chip.toml, or a run's evidence "
     "(for example stages/signoff/<corner>/summary.txt or a simulation log). Large files are cut.",
     "inputSchema": _schema({"path": _PATH, "max_bytes": {"type": "integer", "minimum": 1, "maximum": MAX_READ}}, ["path"])},
    {"name": "new_attempt", "description": "Copy a project (or an earlier attempt of it) into a new attempt directory "
     "that write_file may change. Returns the attempt path.",
     "inputSchema": _schema({"project": _PATH, "base": _PATH}, ["project"])},
    {"name": "write_file", "description": "Replace a file in an attempt (chip.toml, pads.toml, rtl/* or tb/*; refused "
     "if it changes the specification or a testbench, unless the server allows specification changes), or in a "
     "draft project made by create_project (rtl/* and tb/* only).",
     "inputSchema": _schema({"attempt": _PATH, "path": {"type": "string"}, "content": {"type": "string"}},
                            ["attempt", "path", "content"])},
    {"name": "diff", "description": "Unified diff of an attempt against its original project.",
     "inputSchema": _schema({"attempt": _PATH}, ["attempt"])},
    {"name": "spec_questions", "description": "Start here to design a new chip from a description: the questions to "
     "ask the person (function, pins, clock, reset, target, size, behaviours to test), the limits of each target, "
     "the steps of the guided flow and an example spec.toml.",
     "inputSchema": _schema({"target": {"type": "string", "enum": ["librelane", "scl_c1d"]}}, [])},
    {"name": "check_spec", "description": "Check a spec.toml text (format chipauto.spec/1): problems to fix, warnings, "
     "and the spec with defaults filled in. Pin budgets are checked against the target.",
     "inputSchema": _schema({"spec": {"type": "string", "description": "spec.toml contents"}}, ["spec"])},
    {"name": "create_project", "description": "Create a draft project from a checked spec in a new directory under the "
     "root: chip.toml, an RTL skeleton with the exact ports and a testbench with one check per behaviour. With "
     "replace=true an existing draft gets the new spec and keeps its RTL and tests.",
     "inputSchema": _schema({"spec": {"type": "string"}, "directory": _PATH, "replace": {"type": "boolean"},
                             "pdk": {"type": "string", "enum": list(PROCESSES), "description": "open PDK (librelane target); default CHIPAUTO_PDK, else ihp-sg13g2"}},
                            ["spec", "directory"])},
    {"name": "agent_loop", "description": "Run ChipAuto's rule-based fix loop on a project: build, apply one tuning "
     "rule (timing, floorplan with allow_floorplan, routing), build again, in attempt copies. Stops with done or a "
     "handoff such as needs_rtl_change. Can take many minutes.",
     "inputSchema": _schema({"project": _PATH, "max_attempts": {"type": "integer", "minimum": 1, "maximum": 10},
                             "allow_floorplan": {"type": "boolean"}}, ["project"])},
    {"name": "finish_project", "description": "End the draft state of a project made by create_project once its newest "
     "build passed (exit 0): rtl/ and tb/ are no longer writable in place. Ask the person first.",
     "inputSchema": _schema({"project": _PATH}, ["project"])},
    {"name": "suggest", "description": "What ChipAuto's built-in rule policy would change next after the newest run "
     "of a project or attempt, or why it would stop.",
     "inputSchema": _schema({"project": _PATH, "allow_floorplan": {"type": "boolean"}}, ["project"])},
]


INSTRUCTIONS = ("ChipAuto builds digital chips from RTL to a checked layout. To design a new chip from a "
                "description, call spec_questions and follow its steps: interview the person, write and check a "
                "spec, create_project, write the RTL and tests, build until exit 0. To fix an existing project, "
                "build it, read the failed checks and change an attempt copy (new_attempt, write_file). Exit 0 "
                "means every required check passed, 1 a design failure, 2 a check did not run. Never weaken the "
                "specification; the server refuses such changes.")

PROMPT = {"name": "design_chip", "title": "Design a chip with chipauto",
          "description": "Guided flow: interview, spec, project, RTL and tests, build until every check passes.",
          "arguments": [{"name": "idea", "description": "what the chip should do, in a sentence", "required": False},
                        {"name": "target", "description": "librelane (open PDKs) or scl_c1d", "required": False}]}


def design_prompt(arguments: dict) -> dict:
    q = guide.questions(arguments.get("target") or None)
    idea = (arguments.get("idea") or "").strip()
    lines = ["You are helping a person design a digital chip with ChipAuto, through its MCP tools.",
             f"Their idea: {idea}" if idea else "Start by asking what the chip should do.",
             "", "Steps:"] + [f"{i}. {s}" for i, s in enumerate(q["steps"], 1)] + \
            ["", "Questions (skip any the idea already answers; confirm defaults instead of asking):"] + \
            [f"- {x['ask']}" + (f" (default: {x['default']})" if x.get("default") else "") for x in q["questions"]] + \
            ["", "Target limits: " + json.dumps(q["limits"]), "", "Example spec.toml:", q["example"],
             "Never change the clock, pins or behaviours yourself: ask the person, then update spec.toml."]
    return {"description": PROMPT["description"],
            "messages": [{"role": "user", "content": {"type": "text", "text": "\n".join(lines)}}]}


class Server:
    def __init__(self, root: Path, log_path: Path | None = None, allow_spec_changes: bool = False,
                 chipauto: list[str] | None = None, toolchain: Path | None = None, build_timeout: float = 7200.0):
        self.root = Path(root).resolve()
        self.session = uuid.uuid4().hex[:8]
        self.log = RunLog(log_path, self.session)
        self.allow_spec_changes = allow_spec_changes
        self.chipauto = chipauto or [sys.executable, "-m", "chipauto"]
        self.toolchain = toolchain
        self.build_timeout = build_timeout
        self.workspaces: dict[Path, Workspace] = {}
        self.attempt_owner: dict[Path, Workspace] = {}
        self.handlers: dict[str, Callable[[dict], Any]] = {
            "list_projects": self.list_projects, "describe_project": self.describe_project, "build": self.build,
            "report": self.report, "read_file": self.read_file, "new_attempt": self.new_attempt,
            "write_file": self.write_file, "diff": self.diff, "suggest": self.suggest,
            "spec_questions": self.spec_questions, "check_spec": self.check_spec, "create_project": self.create_project,
            "agent_loop": self.agent_loop, "finish_project": self.finish_project}
        self.log.write("session", server="chipauto mcp", version=__version__, root=str(self.root),
                       allow_spec_changes=allow_spec_changes)

    # ------------------------------------------------------------------ helpers
    def path(self, value: str, must_exist: bool = True) -> Path:
        p = Path(value)
        p = (p if p.is_absolute() else self.root / p).resolve()
        try:
            p.relative_to(self.root)
        except ValueError:
            raise ToolError(f"{value} is outside the server root {self.root}")
        if must_exist and not p.exists():
            raise ToolError(f"{value} does not exist")
        return p

    def project(self, value: str) -> Path:
        p = self.path(value)
        if p.is_file() and p.name == "chip.toml":
            p = p.parent
        if not (p / "chip.toml").is_file():
            raise ToolError(f"{value} is not a project (no chip.toml)")
        return p

    def workspace_for(self, original: Path) -> Workspace:
        if original not in self.workspaces:
            self.workspaces[original] = Workspace(original, self.root / "agent-runs", self.session)
        return self.workspaces[original]

    # ------------------------------------------------------------------ tools
    def list_projects(self, args: dict) -> Any:
        found = []
        for chip in sorted(self.root.rglob("chip.toml")):
            rel = chip.parent.relative_to(self.root)
            if {"builds", "agent-runs"} & set(rel.parts) or any(p.startswith(".") for p in rel.parts):
                continue
            raw = read_toml(chip)
            found.append({"project": rel.as_posix(), "target": raw.get("technology", {}).get("id"),
                          "top": raw.get("project", {}).get("top")})
        return found

    def describe_project(self, args: dict) -> Any:
        return describe_project(self.project(args["project"]))

    def build(self, args: dict) -> Any:
        project = self.project(args["project"])
        owner = self.attempt_owner.get(project)
        if owner:
            problems = owner.check(project, self.allow_spec_changes)
            if problems:
                raise ToolError("refused: this attempt " + "; ".join(problems))
        code, tail = run_build(project, self.chipauto, self.toolchain, self.build_timeout)
        run = newest_run(project)
        if run is None:
            raise ToolError(f"the build stopped before creating a run (exit {code}): {tail[-1500:]}")
        summary = summarize(run)
        self.log.write("attempt", actor="mcp", dir=str(project), result=summary,
                       diff=owner.diff(project) if owner else None)
        return summary

    def report(self, args: dict) -> Any:
        from chipauto.report import build_report, render_markdown, render_text
        target = self.path(args["path"])
        report = build_report(target)
        return (render_markdown if args.get("format") == "markdown" else render_text)(report)

    def read_file(self, args: dict) -> Any:
        p = self.path(args["path"])
        if not p.is_file():
            raise ToolError(f"{args['path']} is not a file")
        limit = int(args.get("max_bytes") or 50_000)
        data = p.read_bytes()
        text = data[:limit].decode("utf-8", errors="replace")
        return text + (f"\n[cut: {len(data)} bytes in total]" if len(data) > limit else "")

    def new_attempt(self, args: dict) -> Any:
        original = self.project(args["project"])
        if original in self.attempt_owner:  # an attempt given as the project: branch from it
            workspace, base = self.attempt_owner[original], original
        else:
            workspace = self.workspace_for(original)
            base = self.project(args["base"]) if args.get("base") else None
            if base is not None and self.attempt_owner.get(base) is not workspace:
                raise ToolError("base must be an attempt of the same project")
        attempt = workspace.new_attempt(base)
        self.attempt_owner[attempt.resolve()] = workspace
        return {"attempt": attempt.relative_to(self.root).as_posix(), "original": workspace.original.relative_to(self.root).as_posix()}

    def write_file(self, args: dict) -> Any:
        attempt = self.project(args["attempt"])
        owner = self.attempt_owner.get(attempt)
        rel = Path(args["path"])
        if owner is None and guide.is_draft(attempt):
            if rel.is_absolute() or ".." in rel.parts or not rel.as_posix().startswith(("rtl/", "tb/")):
                raise ToolError("in a draft project write_file may change only rtl/ and tb/; change spec.toml and "
                                "call create_project with replace=true for anything else")
            target = attempt / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(args["content"], encoding="utf-8")
            return {"written": rel.as_posix(), "bytes": len(args["content"].encode()), "draft": True}
        if owner is None:
            raise ToolError("write_file only changes attempts made by new_attempt in this session, or draft projects")
        if rel.is_absolute() or ".." in rel.parts or not rel.as_posix().startswith(WRITABLE):
            raise ToolError(f"write_file may change only {', '.join(WRITABLE)}")
        target = attempt / rel
        old = target.read_bytes() if target.exists() else None
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(args["content"], encoding="utf-8")
        try:
            problems = owner.check(attempt, self.allow_spec_changes)
        except WorkspaceError as error:
            problems = [str(error)]
        if problems:  # undo, so the attempt stays valid
            if old is None:
                target.unlink()
            else:
                target.write_bytes(old)
            raise ToolError("refused and undone: " + "; ".join(problems))
        return {"written": rel.as_posix(), "bytes": len(args["content"].encode())}

    def diff(self, args: dict) -> Any:
        attempt = self.project(args["attempt"])
        owner = self.attempt_owner.get(attempt)
        if owner is None:
            raise ToolError("not an attempt of this session")
        return owner.diff(attempt) or "(no changes)"

    def suggest(self, args: dict) -> Any:
        project = self.project(args["project"])
        run = newest_run(project)
        if run is None:
            raise ToolError("no finished run yet; call build first")
        raw = read_toml(project / "chip.toml")
        decision = decide(summarize(run), raw.get("technology", {}).get("id"), (raw.get("clock") or {}).get("period_ns"),
                          set(), bool(args.get("allow_floorplan")))
        if isinstance(decision, Action):
            return {"next": decision.rule, "rationale": decision.rationale, "librelane": decision.librelane,
                    "floorplan_scale": decision.floorplan_scale}
        return {"stop": decision.outcome, "reason": decision.reason}

    def spec_questions(self, args: dict) -> Any:
        return guide.questions(args.get("target"))

    def check_spec(self, args: dict) -> Any:
        return guide.check_spec(args["spec"])

    def create_project(self, args: dict) -> Any:
        directory = self.path(args["directory"], must_exist=False)
        if directory.exists() and args.get("replace") and not guide.is_draft(directory):
            raise ToolError("replace works only on a draft project")
        result = guide.create_project(args["spec"], directory, force=bool(args.get("replace")), pdk=args.get("pdk") or os.environ.get("CHIPAUTO_PDK") or "ihp-sg13g2")
        result["project"] = directory.relative_to(self.root).as_posix()
        return result

    def agent_loop(self, args: dict) -> Any:
        project = self.project(args["project"])
        if project in self.attempt_owner:
            raise ToolError("run agent_loop on a project, not on an attempt")
        result = run_agent(project, self.root / "agent-runs", int(args.get("max_attempts") or 5),
                           bool(args.get("allow_floorplan")), self.toolchain, chipauto=self.chipauto,
                           timeout=self.build_timeout, echo=lambda *_: None)
        for key in ("best_attempt", "log"):
            if result.get(key):
                try:
                    result[key] = Path(result[key]).resolve().relative_to(self.root).as_posix()
                except ValueError:
                    pass
        return result

    def finish_project(self, args: dict) -> Any:
        project = self.project(args["project"])
        if not guide.is_draft(project):
            raise ToolError("not a draft project")
        run = newest_run(project)
        if run is None or summarize(run)["exit_code"] != 0:
            raise ToolError("the newest build of this draft has not passed (exit 0); build it first")
        (project / guide.DRAFT).unlink()
        return {"project": project.relative_to(self.root).as_posix(), "draft": False}

    # ------------------------------------------------------------------ protocol
    def call(self, name: str, args: dict) -> dict:
        handler = self.handlers.get(name)
        if handler is None:
            return {"content": [{"type": "text", "text": f"unknown tool {name}"}], "isError": True}
        try:
            value = handler(args or {})
            error = False
        except (ToolError, WorkspaceError, ValueError, OSError, guide.SpecError) as exc:
            value, error = str(exc), True
        text = value if isinstance(value, str) else json.dumps(value, indent=2, default=str)
        self.log.write("tool", tool=name, arguments={k: (v if k != "content" else f"<{len(v)} chars>") for k, v in (args or {}).items()},
                       error=error, result=text[:2000])
        result: dict = {"content": [{"type": "text", "text": text}], "isError": error}
        if not error and isinstance(value, (dict, list)):
            result["structuredContent"] = value if isinstance(value, dict) else {"items": value}
        return result

    def handle(self, message: dict) -> dict | None:
        method, ident = message.get("method"), message.get("id")
        if ident is None:  # notifications (initialized, cancelled) need no answer
            return None
        try:
            if method == "initialize":
                asked = (message.get("params") or {}).get("protocolVersion")
                version = asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
                result = {"protocolVersion": version,
                          "capabilities": {"tools": {"listChanged": False}, "prompts": {"listChanged": False}},
                          "serverInfo": {"name": "chipauto", "version": __version__},
                          "instructions": INSTRUCTIONS}
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "prompts/list":
                result = {"prompts": [PROMPT]}
            elif method == "prompts/get":
                params = message.get("params") or {}
                if params.get("name") != PROMPT["name"]:
                    return {"jsonrpc": "2.0", "id": ident, "error": {"code": -32602, "message": f"unknown prompt {params.get('name')}"}}
                result = design_prompt(params.get("arguments") or {})
            elif method == "tools/call":
                params = message.get("params") or {}
                result = self.call(params.get("name"), params.get("arguments") or {})
            else:
                return {"jsonrpc": "2.0", "id": ident, "error": {"code": -32601, "message": f"method not found: {method}"}}
        except Exception as exc:  # a bug in a tool must not kill the session
            return {"jsonrpc": "2.0", "id": ident, "error": {"code": -32603, "message": f"{type(exc).__name__}: {exc}"}}
        return {"jsonrpc": "2.0", "id": ident, "result": result}

    def serve(self, stdin: TextIO = sys.stdin, stdout: TextIO = sys.stdout) -> None:
        for line in stdin:
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
            else:
                reply = self.handle(message) if isinstance(message, dict) else \
                    {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "batches are not supported"}}
            if reply is not None:
                stdout.write(json.dumps(reply) + "\n")
                stdout.flush()
