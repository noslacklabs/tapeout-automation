"""``chipflow dataset export``: turn agent run logs into chat-format training data for LoRA fine-tuning.

Each example is one decision: the model sees the specification, the earlier changes in the session and the
newest build result, and answers with one JSON object, either a change to make or a reason to stop. The
format (``{"messages": [...], "metadata": {...}}``, roles system/user/assistant) is what TRL's SFTTrainer and
LLaMA-Factory read directly, with the chat template of the base model (for example Qwen2.5-Coder or Qwen3).

What gets in, by default:

* every decision of a session that ended with every required check passing (the whole path worked);
* every stop decision, because each stop names the evidence it rests on;
* not the changes of sessions that never passed (``--include-unverified`` keeps them, marked);
* nothing from the confidential SCL target (``--include-private`` keeps it, for private use only);
* no absolute paths, run directories or file contents: only summaries and the edits themselves.
"""
from __future__ import annotations

from collections import Counter
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Iterable

from chipflow import __version__
from chipflow.agent.log import read_log

FORMAT = "chipflow.dataset/1"
PUBLIC_TARGETS = {"librelane"}
PATH = re.compile(r"(?:/(?:home|tmp|opt|nix|root|Users|mnt|var|work)/|(?<![A-Za-z])[A-Za-z]:\\(?=\w))[^\s'\"),\]]*")
MAX_MESSAGE = 240

SYSTEM = """You are the implementation agent for chipflow, a digital chip flow that checks every build itself.
You get a chip project's specification, the changes already tried in this session, and the newest build result.
Reply with exactly one JSON object and nothing else:
- to change the implementation: {"action": "<name>", "edits": {"<key>": <value>, ...}, "reason": "<why>"}
  where keys are "floorplan.die_um" (a [width, height] list in micrometres), "floorplan.core_utilization_pct",
  or "librelane.<VARIABLE>" for LibreLane tuning (for example PL_RESIZER_SETUP_SLACK_MARGIN, SYNTH_STRATEGY);
- to stop: {"stop": "<outcome>", "reason": "<why>"} with outcome one of done, needs_rtl_change,
  needs_spec_change, needs_review, out_of_rules.
Never change the specification (clock, reset, I/O constraints, technology, tests): if only that would help,
stop with needs_spec_change. If the RTL fails its own testbench, stop with needs_rtl_change.
Exit codes: 0 every required check passed, 1 the design failed a check, 2 a check did not run."""


def scrub(value: Any) -> Any:
    if isinstance(value, str):
        return PATH.sub("<path>", value)
    if isinstance(value, list):
        return [scrub(v) for v in value]
    if isinstance(value, dict):
        return {k: scrub(v) for k, v in value.items()}
    return value


def _result_view(result: dict) -> dict:
    """The parts of a build summary a decision rests on, trimmed and without paths."""
    view = {
        "exit_code": result.get("exit_code"),
        "failed": [{"check": f["id"], "status": f["status"], "detail": (f.get("message") or "")[:MAX_MESSAGE]}
                   for f in result.get("failed", [])],
        "timing_ns": [{"corner": t.get("corner"), "setup_slack": t.get("setup_ns"), "hold_slack": t.get("hold_ns"),
                       "violations": t.get("violations")} for t in result.get("timing", [])],
        "size": {k: v for k, v in (result.get("design") or {}).items() if k in ("cells", "die_area_um2", "utilization_pct")},
        "tool_errors": [e.get("code") for e in result.get("flow_errors", [])],
    }
    # NOT RUN lists can be long when a flow stops early; keep them readable.
    not_run = [f for f in view["failed"] if f["status"] == "NOT RUN"]
    if len(not_run) > 6:
        view["failed"] = [f for f in view["failed"] if f["status"] != "NOT RUN"]
        view["not_run_count"] = len(not_run)
        view["not_run_reason"] = not_run[0]["detail"]
    return scrub(view)


def _raw_from_attempt(attempt: dict) -> dict:
    """Older logs carry no spec or settings; read them from the attempt copy if it is still on disk."""
    chip = Path(attempt.get("dir") or "") / "chip.toml"
    if chip.is_file():
        import tomllib
        return tomllib.loads(chip.read_text(encoding="utf-8"))
    return {}


def _ports(rows: list) -> list[dict]:
    return [{k: r[k] for k in ("port", "width", "max_ns", "load_pf") if k in r} for r in rows or [] if isinstance(r, dict)]


def _spec_view(session: dict, first_attempt: dict) -> dict:
    spec = session.get("spec") or {}
    if not spec:
        raw = _raw_from_attempt(first_attempt)
        spec = {k: raw.get(k) for k in ("clock", "reset", "io", "verification")}
    clock, io = spec.get("clock") or {}, spec.get("io") or {}
    files = first_attempt.get("files") or {}
    return scrub({"target": session.get("target"), "top": session.get("top"),
                  "rtl_files": sorted(f for f in files if f.startswith("rtl/")),
                  "clock": {k: clock[k] for k in ("port", "period_ns") if k in clock},
                  "reset": spec.get("reset"),
                  "inputs": _ports(io.get("inputs")), "outputs": _ports(io.get("outputs")),
                  "tests": len(((spec.get("verification") or {}).get("rtl_tests")) or []),
                  "floorplan_changes_allowed": bool((session.get("settings") or {}).get("allow_floorplan"))})


def _implementation_view(attempt: dict) -> dict:
    impl = attempt.get("implementation")
    if impl is None:
        raw = _raw_from_attempt(attempt)
        impl = {"floorplan": raw.get("floorplan") or {}, "librelane": raw.get("librelane") or {}}
    return scrub(impl)


def _answer(decision: dict, next_attempt: dict | None) -> dict:
    if "stop" in decision:
        stop = decision["stop"]
        return {"stop": stop["outcome"], "reason": scrub(stop["reason"])}
    action = decision["action"]
    edits = (next_attempt or {}).get("change", {}).get("edits") or {}
    if not edits:  # fall back to the policy's own description of the change
        edits = {f"librelane.{k}": v for k, v in (action.get("librelane") or {}).items()}
        if action.get("floorplan_scale"):
            edits["floorplan.scale"] = action["floorplan_scale"]
    return {"action": action["rule"], "edits": edits, "reason": scrub(action["rationale"])}


def _progress(before: dict, after: dict | None) -> str:
    if after is None:
        return "unknown"
    b, a = before.get("exit_code", 2), after.get("exit_code", 2)
    if a < b:
        return "improved"
    if a > b:
        return "worse"
    fb = {f["id"] for f in before.get("failed", [])}
    fa = {f["id"] for f in after.get("failed", [])}
    return "improved" if fa < fb else "same" if fa == fb else "worse"


def sessions(records: Iterable[dict]) -> dict[str, list[dict]]:
    grouped: dict[str, list[dict]] = {}
    for record in records:
        if str(record.get("schema", "")).startswith("chipflow.agent.log/"):
            grouped.setdefault(record["session"], []).append(record)
    return grouped


def examples_from_session(records: list[dict], source: str, include_unverified: bool = False,
                          include_private: bool = False) -> tuple[list[dict], Counter]:
    """Training examples from one session's records, and counts of what was left out and why."""
    skipped: Counter = Counter()
    session = next((r for r in records if r["kind"] == "session"), None)
    end = next((r for r in records if r["kind"] == "end"), None)
    attempts = {r["attempt"]: r for r in records if r["kind"] == "attempt" and "attempt" in r}
    decisions = {r["attempt"]: r for r in records if r["kind"] == "decision"}
    if session is None or not attempts or session.get("target") is None:
        skipped["not an agent session"] += 1
        return [], skipped
    if session["target"] not in PUBLIC_TARGETS and not include_private:
        skipped[f"private target {session['target']}"] += len(decisions)
        return [], skipped
    outcome = (end or {}).get("outcome", "unfinished")
    spec = _spec_view(session, attempts[min(attempts)])
    history: list[dict] = []
    out = []
    for number in sorted(decisions):
        attempt, decision = attempts.get(number), decisions[number]
        if attempt is None:
            continue
        nxt = attempts.get(number + 1)
        answer = _answer(decision, nxt)
        is_stop = "stop" in answer
        progress = None if is_stop else _progress(attempt["result"], (nxt or {}).get("result"))
        verified = is_stop or outcome == "done"
        if not verified and not include_unverified:
            skipped["change in a session that never passed"] += 1
        else:
            state = {"specification": spec, "attempt": number, "implementation": _implementation_view(attempt),
                     "earlier_changes": list(history), "result": _result_view(attempt["result"])}
            ident = hashlib.sha256(json.dumps([source, session["session"], number], sort_keys=True).encode()).hexdigest()[:16]
            out.append({
                "messages": [{"role": "system", "content": SYSTEM},
                             {"role": "user", "content": json.dumps(state, sort_keys=True)},
                             {"role": "assistant", "content": json.dumps(answer, sort_keys=True)}],
                "metadata": {"id": ident, "format": FORMAT, "source": source, "session": session["session"],
                             "target": session["target"], "top": session.get("top"), "attempt": number,
                             "kind": "stop" if is_stop else "action", "label_source": decision.get("actor", "rules"),
                             "session_outcome": outcome, "verified": verified, "next_progress": progress},
            })
        if not is_stop:
            history.append({"action": answer["action"], "edits": answer["edits"],
                            "then_exit_code": (nxt or {}).get("result", {}).get("exit_code")})
    return out, skipped


OUTCOMES = {"done", "needs_rtl_change", "needs_spec_change", "needs_review", "out_of_rules"}
SPEC_KEYS = ("clock", "reset", "io", "technology", "verification", "pads")


def check_example(example: dict) -> list[str]:
    """Problems with one example; empty when it is well formed and teaches nothing that breaks the rules."""
    problems = []
    roles = [m.get("role") for m in example.get("messages", [])]
    if roles != ["system", "user", "assistant"]:
        problems.append(f"roles {roles}")
        return problems
    try:
        json.loads(example["messages"][1]["content"])
        answer = json.loads(example["messages"][2]["content"])
    except json.JSONDecodeError as error:
        return [f"not JSON: {error}"]
    if "stop" in answer:
        if answer["stop"] not in OUTCOMES or set(answer) != {"stop", "reason"}:
            problems.append(f"bad stop {answer}")
    elif set(answer) == {"action", "edits", "reason"}:
        for key in answer["edits"]:
            if not key.startswith(("floorplan.", "librelane.")) or key.split(".")[1] in SPEC_KEYS:
                problems.append(f"edit outside the implementation: {key}")
    else:
        problems.append(f"answer is neither a stop nor an action: {sorted(answer)}")
    texts = [m["content"] for m in example["messages"]] + [str(v) for v in (example.get("metadata") or {}).values()]
    if any(PATH.search(t.replace("<path>", "")) for t in texts):
        problems.append("contains an absolute path")
    return problems


def _split(example: dict, val_fraction: float) -> str:
    """Whole sessions go to one side, so a path is never split between train and validation."""
    h = int(hashlib.sha256(example["metadata"]["session"].encode()).hexdigest(), 16) % 1000
    return "val" if h < val_fraction * 1000 else "train"


LLAMA_FACTORY = {
    "chipflow_agent": {"file_name": "train.jsonl", "formatting": "sharegpt",
                       "columns": {"messages": "messages"},
                       "tags": {"role_tag": "role", "content_tag": "content", "user_tag": "user",
                                "assistant_tag": "assistant", "system_tag": "system"}},
    "chipflow_agent_val": {"file_name": "val.jsonl", "formatting": "sharegpt",
                           "columns": {"messages": "messages"},
                           "tags": {"role_tag": "role", "content_tag": "content", "user_tag": "user",
                                    "assistant_tag": "assistant", "system_tag": "system"}},
}


def export(logs: list[Path], out: Path, val_fraction: float = 0.2, include_unverified: bool = False,
           include_private: bool = False) -> dict:
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    examples, skipped, sources = [], Counter(), []
    seen = set()
    for log in logs:
        records = read_log(log)
        sources.append({"file": Path(log).name, "sha256": hashlib.sha256(Path(log).read_bytes()).hexdigest(),
                        "records": len(records)})
        for session_records in sessions(records).values():
            found, why = examples_from_session(session_records, Path(log).stem, include_unverified, include_private)
            skipped.update(why)
            for example in found:
                bad = check_example(example)
                if bad:
                    skipped["malformed: " + bad[0][:60]] += 1
                    continue
                key = (example["messages"][1]["content"], example["messages"][2]["content"])
                if key in seen:
                    skipped["duplicate"] += 1
                    continue
                seen.add(key)
                examples.append(example)
    splits = {"train": [], "val": []}
    for example in examples:
        splits[_split(example, val_fraction)].append(example)
    if not splits["val"] and len(splits["train"]) > 1:  # tiny sets: keep at least one session for validation
        last = splits["train"][-1]["metadata"]["session"]
        splits["val"] = [e for e in splits["train"] if e["metadata"]["session"] == last]
        splits["train"] = [e for e in splits["train"] if e["metadata"]["session"] != last]
    for name, rows in splits.items():
        with (out / f"{name}.jsonl").open("w", encoding="utf-8") as handle:
            for row in rows:
                handle.write(json.dumps(row, sort_keys=True) + "\n")
    (out / "dataset_info.json").write_text(json.dumps(LLAMA_FACTORY, indent=2) + "\n", encoding="utf-8")
    kinds = Counter(e["metadata"]["kind"] for e in examples)
    answers = Counter((json.loads(e["messages"][2]["content"]).get("stop") or json.loads(e["messages"][2]["content"])["action"])
                      for e in examples)
    manifest = {"format": FORMAT, "chipflow": __version__, "examples": len(examples),
                "train": len(splits["train"]), "val": len(splits["val"]), "kinds": dict(kinds),
                "answers": dict(sorted(answers.items())), "skipped": dict(skipped), "sources": sources,
                "filters": {"include_unverified": include_unverified, "include_private": include_private,
                            "val_fraction": val_fraction},
                "public": not include_private}
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def _parse_answer(text: str) -> dict | None:
    """The first JSON object in a model's reply, tolerating a code fence around it."""
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`").split("\n", 1)[-1]
    start = text.find("{")
    if start < 0:
        return None
    try:
        value, _ = json.JSONDecoder().raw_decode(text[start:])
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


def score(data: Path, predictions: Path) -> dict:
    """Compare a model's replies (JSONL rows of {"id", "output"}) with the labels in an exported split.

    ``valid``: the reply is one well-formed answer that keeps to the implementation; ``decision``: same stop
    outcome or same action; ``exact``: same decision and, for actions, the same edits. The labels come from
    the rule policy, so this measures agreement with the rules, not better designs.
    """
    labels = {}
    for line in Path(data).read_text(encoding="utf-8").splitlines():
        if line.strip():
            row = json.loads(line)
            labels[row["metadata"]["id"]] = row
    outputs = {}
    for line in Path(predictions).read_text(encoding="utf-8").splitlines():
        if line.strip():
            row = json.loads(line)
            outputs[str(row["id"])] = str(row.get("output", ""))
    counts = Counter()
    by_kind: dict[str, Counter] = {}
    for key, row in labels.items():
        want = json.loads(row["messages"][2]["content"])
        got = _parse_answer(outputs[key]) if key in outputs else None
        kind = by_kind.setdefault(row["metadata"]["kind"], Counter())
        counts["examples"] += 1
        kind["examples"] += 1
        if key not in outputs:
            counts["missing"] += 1
            continue
        probe = dict(row, messages=row["messages"][:2] + [{"role": "assistant", "content": json.dumps(got)}])
        if got is None or check_example(probe):
            continue
        counts["valid"] += 1
        same = (got.get("stop") == want.get("stop")) if "stop" in want else (got.get("action") == want.get("action"))
        if same:
            counts["decision"] += 1
            kind["decision"] += 1
            if "stop" in want or got.get("edits") == want.get("edits"):
                counts["exact"] += 1
                kind["exact"] += 1
    n = counts["examples"] or 1
    return {"examples": counts["examples"], "missing": counts["missing"],
            "valid": round(counts["valid"] / n, 3), "decision": round(counts["decision"] / n, 3),
            "exact": round(counts["exact"] / n, 3),
            "by_kind": {k: {"examples": c["examples"], "decision": round(c["decision"] / (c["examples"] or 1), 3)}
                        for k, c in sorted(by_kind.items())},
            "unknown_ids": sorted(set(outputs) - set(labels))[:10]}
