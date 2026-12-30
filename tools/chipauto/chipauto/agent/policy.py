"""The built-in rule policy: small, explainable implementation changes that never touch the specification.

Each rule names the failure it answers, changes one thing, and is tried at most once per step of its ladder.
Anything the rules cannot answer ends the loop with a handoff that says who has to act: an RTL change, a
specification change (a human decision) or a closer look at the evidence.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

SPEC_CHECKS = {"configuration", "flow_constraints", "timing_coverage", "toolchain", "lint", "mapped_netlist"}
FUNCTIONAL = {"rtl_tests"}
FLOORPLAN_CODES = ("PDN-", "GPL-", "DPL-", "IFP-", "PPL-", "TAP-")
SETUP_LIMIT = 0.25  # beyond a quarter of the period, tuning will not close setup


@dataclass(frozen=True)
class Action:
    rule: str
    rationale: str
    librelane: dict[str, Any] = field(default_factory=dict)   # [librelane] overrides to set
    floorplan_scale: float | None = None                       # grow die_um by this factor
    floorplan: dict[str, Any] | None = None                    # absolute die_um / core_utilization_pct (model policy)


@dataclass(frozen=True)
class Stop:
    outcome: str      # done | needs_rtl_change | needs_spec_change | needs_review | out_of_rules
    reason: str


def _failed(summary: dict) -> dict[str, dict]:
    return {f["id"]: f for f in summary["failed"]}


def _worst(summary: dict, key: str) -> float | None:
    values = [t[key] for t in summary["timing"] if isinstance(t.get(key), (int, float))]
    return min(values) if values else None


def decide(summary: dict, target: str, period_ns: float | None, tried: set[str],
           allow_floorplan: bool = False) -> Action | Stop:
    if summary["exit_code"] == 0:
        return Stop("done", "every required check passed")
    failed = _failed(summary)
    if FUNCTIONAL & failed.keys() and failed["rtl_tests"]["status"] == "FAIL":
        return Stop("needs_rtl_change", "the RTL fails its own testbench: " + failed["rtl_tests"]["message"]
                    + ". No implementation setting can fix behaviour; the RTL has to change.")
    for gate in ("toolchain", "configuration"):
        if gate in failed:
            return Stop("needs_review", f"{gate} {failed[gate]['status']}: {failed[gate]['message']}. Fix the "
                        "toolchain or the project before building again.")
    codes = [e["code"] for e in summary.get("flow_errors", [])]
    flow_stopped = target == "librelane" and "librelane" in summary.get("stage_errors", {})
    if flow_stopped and any(c.startswith(FLOORPLAN_CODES) for c in codes):
        code = next(c for c in codes if c.startswith(FLOORPLAN_CODES))
        if not allow_floorplan:
            return Stop("needs_spec_change", f"the flow stopped at {code} (die too small for the design or its "
                        "power grid). Growing the die needs --allow-floorplan.")
        step = f"floorplan-grow-{sum(1 for t in tried if t.startswith('floorplan-grow'))}"
        return Action(step, f"the flow stopped at {code}: the die is too small; grow it by 25%", floorplan_scale=1.25)
    if flow_stopped:
        return Stop("needs_review", "the flow stopped before finishing" + (f" at {', '.join(codes)}" if codes else "")
                    + "; no rule covers this error. Read the flow log.")
    spec = sorted(c for c in SPEC_CHECKS & failed.keys() if failed[c]["status"] == "FAIL")
    if spec:
        return Stop("needs_review", f"{', '.join(spec)} failed; that is the project or the RTL, not something "
                    "tuning can change.")
    if target != "librelane":
        return Stop("out_of_rules", f"the rule policy has no implementation knobs for the {target} target yet")

    setup, hold = _worst(summary, "setup_ns"), _worst(summary, "hold_ns")
    if "timing_setup" in failed and failed["timing_setup"]["status"] == "FAIL":
        if setup is not None and period_ns and -setup > SETUP_LIMIT * period_ns:
            return Stop("needs_spec_change", f"worst setup slack {setup:.3f} ns is more than a quarter of the "
                        f"{period_ns:g} ns period: tuning will not close it. Pipeline the RTL or choose a slower "
                        "clock (a specification change).")
        margin = round(max(0.05, -setup if setup is not None else 0.1) * 1.5, 3)
        ladder = [("setup-margin", {"PL_RESIZER_SETUP_SLACK_MARGIN": margin, "GRT_RESIZER_SETUP_SLACK_MARGIN": margin}),
                  ("synth-delay", {"SYNTH_STRATEGY": "DELAY 1"}),
                  ("synth-delay-3", {"SYNTH_STRATEGY": "DELAY 3"})]
        for rule, change in ladder:
            if rule not in tried:
                return Action(rule, f"setup fails by {-(setup or 0):.3f} ns; {rule}: {change}", librelane=change)
        return Stop("needs_rtl_change", "setup still fails after the resizer margin and delay-driven synthesis")
    if "timing_hold" in failed and failed["timing_hold"]["status"] == "FAIL":
        for i, margin in enumerate((0.15, 0.3)):
            rule = f"hold-margin-{i}"
            if rule not in tried:
                change = {"PL_RESIZER_HOLD_SLACK_MARGIN": margin, "GRT_RESIZER_HOLD_SLACK_MARGIN": margin}
                return Action(rule, f"hold fails by {-(hold or 0):.3f} ns; raise the hold repair margin to {margin} ns",
                              librelane=change)
        return Stop("needs_review", "hold still fails after raising the repair margin; check the input delays")
    if {"routing", "drc", "antenna"} & failed.keys():
        ladder = [("antenna-repair", {"GRT_ANTENNA_REPAIR_ITERS": 10, "DRT_ANTENNA_REPAIR_ITERS": 10}),
                  ("route-adjust", {"GRT_ADJUSTMENT": 0.15})]
        for rule, change in ladder:
            if rule not in tried:
                return Action(rule, f"{', '.join(sorted({'routing', 'drc', 'antenna'} & failed.keys()))} failed; {change}",
                              librelane=change)
        if allow_floorplan and "floorplan-grow-routing" not in tried:
            return Action("floorplan-grow-routing", "routing still fails; grow the die by 25%", floorplan_scale=1.25)
        return Stop("needs_review", "routing or DRC still fails after the routing rules")
    if "routed_tests" in failed and failed["routed_tests"]["status"] == "FAIL":
        return Stop("needs_review", "the RTL passes but the routed netlist fails its testbench: check for "
                    "X-propagation, reset or timing assumptions in the testbench")
    return Stop("out_of_rules", "no rule matches: " + ", ".join(f"{k} {v['status']}" for k, v in failed.items()))
