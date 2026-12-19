"""``chipflow agent``: build, read the result, change one implementation setting, build again.

Runs in attempt copies under ``--out`` and never edits the original project. The rule policy makes every
choice here; an AI client can drive the same steps through ``chipflow mcp`` instead.
"""
from __future__ import annotations

from dataclasses import asdict
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import uuid

from .log import RunLog
from .policy import Action, Stop, decide
from .summary import summarize
from .workspace import Workspace, file_hashes, implementation_of, read_toml, spec_of


class AgentError(ValueError):
    pass


def _toml_value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value)
    raise AgentError(f"unsupported override value {value!r}")


def apply_action(chip: Path, action: Action) -> dict:
    """Edit chip.toml in place for one action; return the edits made."""
    text = chip.read_text(encoding="utf-8")
    edits: dict = {}
    if action.floorplan_scale:
        die = re.search(r"^(die_um\s*=\s*)\[\s*([0-9.]+)\s*,\s*([0-9.]+)\s*\]", text, re.M)
        util = re.search(r"^(core_utilization_pct\s*=\s*)([0-9.]+)", text, re.M)
        if die:
            w, h = (round(float(die.group(i)) * action.floorplan_scale, 1) for i in (2, 3))
            text = text[:die.start()] + f"{die.group(1)}[{w}, {h}]" + text[die.end():]
            edits["floorplan.die_um"] = [w, h]
        elif util:
            u = round(float(util.group(2)) / action.floorplan_scale, 1)
            text = text[:util.start()] + f"{util.group(1)}{u}" + text[util.end():]
            edits["floorplan.core_utilization_pct"] = u
        else:
            raise AgentError("chip.toml has no floorplan size to change")
    for key, value in (action.floorplan or {}).items():
        if key == "die_um":
            found = re.search(r"^(die_um\s*=\s*)\[[^\]]*\]", text, re.M)
            line = f"[{float(value[0])}, {float(value[1])}]"
        else:
            found = re.search(rf"^({key}\s*=\s*)[0-9.]+", text, re.M)
            line = repr(float(value))
        if not found:
            raise AgentError(f"chip.toml has no floorplan.{key} to change")
        text = text[:found.start()] + found.group(1) + line + text[found.end():]
        edits[f"floorplan.{key}"] = value
    if action.librelane:
        if not re.search(r"^\[librelane\]\s*$", text, re.M):
            text = text.rstrip("\n") + "\n\n[librelane]\n"
        for key, value in action.librelane.items():
            line = f"{key} = {_toml_value(value)}"
            section = re.search(r"^\[librelane\]\s*$", text, re.M)
            rest = text[section.end():]
            nxt = re.search(r"^\[", rest, re.M)
            body = rest[:nxt.start()] if nxt else rest
            existing = re.search(rf"^{re.escape(key)}\s*=.*$", body, re.M)
            if existing:
                body = body[:existing.start()] + line + body[existing.end():]
            else:
                body = body.rstrip("\n") + "\n" + line + "\n"
            text = text[:section.end()] + body + (rest[nxt.start():] if nxt else "")
            edits[f"librelane.{key}"] = value
    chip.write_text(text, encoding="utf-8")
    return edits


def build(attempt: Path, chipflow: list[str], toolchain: Path | None, timeout: float) -> tuple[int, str]:
    argv = [*chipflow, "build", str(attempt / "chip.toml")] + (["--toolchain", str(toolchain)] if toolchain else [])
    done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    return done.returncode, (done.stdout + done.stderr)[-4000:]


def _brief(summary: dict) -> str:
    fails = [f["id"] for f in summary["failed"] if f["status"] == "FAIL"]
    not_run = [f["id"] for f in summary["failed"] if f["status"] != "FAIL"]
    parts = [f"{', '.join(fails)} FAIL"] if fails else []
    if not_run:
        parts.append(f"{len(not_run)} checks NOT RUN" if len(not_run) > 3 else f"{', '.join(not_run)} NOT RUN")
    codes = [e["code"] for e in summary.get("flow_errors", [])]
    if codes:
        parts.append(f"flow error {', '.join(codes)}")
    return "; ".join(parts) or "all required checks pass"


def newest_run(attempt: Path) -> Path | None:
    runs = sorted(p for p in (attempt / "builds").glob("run-*") if (p / "result.json").is_file())
    return runs[-1] if runs else None


def _state(spec: dict, number: int, attempt_dir: Path, history: list[dict], summary: dict) -> dict:
    """The decision state in the training format of ``chipflow dataset export``."""
    from chipflow.dataset import _implementation_view, _result_view
    return {"specification": spec, "attempt": number,
            "implementation": _implementation_view({"implementation": implementation_of(read_toml(attempt_dir / "chip.toml"))}),
            "earlier_changes": list(history), "result": _result_view(summary)}


def run_agent(project: Path, out: Path, max_attempts: int = 5, allow_floorplan: bool = False,
              toolchain: Path | None = None, log_path: Path | None = None, chipflow: list[str] | None = None,
              timeout: float = 7200.0, echo=print, model=None) -> dict:
    """``model``: a :class:`chipflow.agent.model.ModelPolicy`; the rules decide when it is None or its answer
    cannot be used."""
    session = uuid.uuid4().hex[:8]
    workspace = Workspace(project, out, session)
    log = RunLog(log_path or (workspace.dir / "agent-log.jsonl"), session)
    chipflow = chipflow or [sys.executable, "-m", "chipflow"]
    raw = workspace.original_raw
    period = (raw.get("clock") or {}).get("period_ns")
    log.write("session", project=str(workspace.original), target=workspace.target, top=raw.get("project", {}).get("top"),
              settings={"max_attempts": max_attempts, "allow_floorplan": allow_floorplan,
                        "policy": "rules" if model is None else "model", **({"model": model.model} if model else {})},
              spec=spec_of(raw), files=file_hashes(workspace.original))
    from chipflow.dataset import _spec_view
    spec_view = _spec_view({"spec": spec_of(raw), "target": workspace.target, "top": raw.get("project", {}).get("top"),
                            "settings": {"allow_floorplan": allow_floorplan}}, {"files": file_hashes(workspace.original)})
    history: list[dict] = []
    actor = "rules"
    tried: set[str] = set()
    action: Action | None = None
    attempt_dir = None
    best = None
    outcome = Stop("out_of_rules", "no attempt ran")
    for number in range(1, max_attempts + 1):
        attempt_dir = workspace.new_attempt(base=attempt_dir)
        edits = apply_action(attempt_dir / "chip.toml", action) if action else {}
        if history and edits:
            history[-1]["edits"] = edits
        problems = workspace.check(attempt_dir)
        if problems:  # the policy itself must never touch the specification
            raise AgentError(f"internal: attempt {number} {problems}")
        echo(f"attempt {number}: {action.rule if action else 'as given'} {edits or ''}".rstrip())
        code, tail = build(attempt_dir, chipflow, toolchain, timeout)
        run = newest_run(attempt_dir)
        summary = summarize(run) if run else {"exit_code": code, "verdict": "INCOMPLETE", "failed": [],
                                              "timing": [], "design": {}, "flow_errors": [], "stage_errors": {"build": tail}}
        log.write("attempt", attempt=number, dir=str(attempt_dir), actor=actor,
                  change=({"rule": action.rule, "rationale": action.rationale, "edits": edits} if action else None),
                  diff=workspace.diff(attempt_dir), files=file_hashes(attempt_dir),
                  implementation=implementation_of(read_toml(attempt_dir / "chip.toml")), result=summary)
        echo(f"  exit {summary['exit_code']}: {_brief(summary)}")
        if best is None or summary["exit_code"] < best[1]["exit_code"]:
            best = (attempt_dir, summary)
        if history and edits:
            history[-1]["then_exit_code"] = summary["exit_code"]
        decision, actor = None, "rules"
        if model is not None:
            from .model import ModelError, to_decision
            try:
                answer, _ = model.ask(_state(spec_view, number, attempt_dir, history, summary))
                decision, actor = to_decision(answer, summary, tried, allow_floorplan), "model"
            except ModelError as error:
                log.write("model_fallback", attempt=number, reason=str(error))
                echo(f"  model answer not used ({error}); the rules decide")
        if decision is None:
            decision = decide(summary, workspace.target, period, tried, allow_floorplan)
        log.write("decision", attempt=number, actor=actor, **({"action": asdict(decision)} if isinstance(decision, Action)
                                                              else {"stop": asdict(decision)}))
        if isinstance(decision, Stop):
            outcome = decision
            break
        tried.add(decision.rule)
        action = decision
        history.append({"action": decision.rule, "edits": {}, "then_exit_code": None})
        echo(f"  next: {decision.rationale}")
    else:
        outcome = Stop("out_of_rules", f"stopped after {max_attempts} attempts")
    result = {"session": session, "outcome": outcome.outcome, "reason": outcome.reason,
              "best_attempt": str(best[0]) if best else None, "best_exit_code": best[1]["exit_code"] if best else None,
              "attempts": len(workspace.attempts()), "log": str(log.path),
              "diff": workspace.diff(best[0]) if best else ""}
    log.write("end", **{k: v for k, v in result.items() if k != "diff"})
    return result
