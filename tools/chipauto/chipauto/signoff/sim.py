"""Simulation checks shared by every target: RTL tests, routed-netlist tests with SDF, and a delay probe.

A project testbench prints one ``PASS:`` or ``FAIL:`` line per case. ChipAuto
runs it on the RTL (``rtl_tests``) and on the routed netlist with the cell
models, once without delays and once per SDF corner (``routed_tests``). An
SDF run that annotates nothing would still pass a functional test, so the
``sdf_annotation_probe`` check watches the DUT outputs: without SDF, outputs
must change exactly at a clock edge; with each SDF, strictly after it.

Simulator: Icarus Verilog. Its own limits are recorded, not hidden: SDF timing
checks are ignored (setup/hold is the STA's job), and edge-sensitive ``ifnone``
paths, which Icarus rejects, are removed from a recorded working copy of the
cell models (or lose only the ``ifnone`` keyword when the cell has no other
path between those pins), SDF paths written twice for the same pins get the
outer delays of both, and bare ``COND`` expressions in OpenSTA's SDF are parenthesized
in a recorded working copy of each SDF. Icarus takes the min:typ:max choice from ``-T``, not from
``$sdf_annotate``; OpenSTA's per-corner SDFs carry early::late triples with no
typical value, so the fast corner runs with early delays (``-Tmin``) and the
typical and slow corners with late delays (``-Tmax``). Interconnect delays are
annotated (``-ginterconnect``).
"""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
from typing import Any, Mapping, Sequence

from chipauto.runner.execution import run_command, sha256_file
from chipauto.runner.results import CheckResult, CheckStatus

from .evidence import Evidence, not_run
from .parameters import parameter_override_problems

PROBE = "CHIPAUTO_PROBE"


@dataclass(frozen=True)
class Testbench:
    path: Path
    expected_passes: int
    instance: str | None = None   # hierarchical DUT path, e.g. "counter_tb.dut"; needed for routed runs

    @property
    def top(self) -> str | None:
        return self.instance.split(".", 1)[0] if self.instance else None


@dataclass(frozen=True)
class SdfRun:
    kind: str     # "min", "typ" or "max"
    path: Path


_SDF_COND_TARGETS = frozenset({
    "IOPATH", "PORT", "INTERCONNECT", "NETDELAY", "DEVICE",
    "SETUP", "HOLD", "SETUPHOLD", "RECOVERY", "REMOVAL", "RECREM",
    "SKEW", "WIDTH", "PERIOD", "NOCHANGE", "COND",
})
_COND_HEAD = re.compile(r"\(\s*COND(?=\s)")
_SDF_KEYWORD = re.compile(r"\(\s*([A-Z_]+)\b")
_EDGE = re.compile(r"(?:posedge|negedge)\b")
_SKIPPABLE = r'"|//|/\*'
_NEXT_COND = re.compile(rf"{_SKIPPABLE}|\(")
_NEXT_PAREN = re.compile(rf"{_SKIPPABLE}|[()]")
_NEXT_PATH_END = re.compile(rf"{_SKIPPABLE}|[();]")
_NEXT_IFNONE = re.compile(rf"{_SKIPPABLE}|(?<![\w$])ifnone\b")
_COND_OP = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*"|(?<![&|~^!])([&|])(?![&|=])')


def _skip_string_or_comment(text: str, pos: int) -> int:
    if text[pos] == '"':
        pos += 1
        while pos < len(text):
            if text[pos] == "\\" and pos + 1 < len(text):
                pos += 2
            elif text[pos] == '"':
                return pos + 1
            else:
                pos += 1
        raise ValueError("unterminated string literal")
    if text.startswith("//", pos):
        end = text.find("\n", pos)
        return len(text) if end == -1 else end + 1
    if text.startswith("/*", pos):
        end = text.find("*/", pos + 2)
        if end == -1:
            raise ValueError("unterminated block comment")
        return end + 2
    return pos


def _check_paren_balance(text: str) -> None:
    depth = pos = 0
    while found := _NEXT_PAREN.search(text, pos):
        pos = found.end()
        if found.group() == "(":
            depth += 1
        elif found.group() == ")":
            depth -= 1
            if depth < 0:
                raise ValueError("unbalanced closing parenthesis in SDF")
        else:
            pos = _skip_string_or_comment(text, found.start())
    if depth != 0:
        raise ValueError("unbalanced opening parenthesis in SDF")


def _is_fully_wrapped(expr: str) -> bool:
    if not expr.startswith("(") or not expr.endswith(")"):
        return False
    depth = 0
    pos = 0
    n = len(expr)
    while pos < n:
        ch = expr[pos]
        if ch == '"' or (ch == "/" and pos + 1 < n and expr[pos + 1] in "/*"):
            pos = _skip_string_or_comment(expr, pos)
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return pos == n - 1
        pos += 1
    return False


def _cond_expr(expr: str) -> str:
    return _COND_OP.sub(lambda m: m.group(1) * 2 if m.group(1) else m.group(0), expr)


def _rewrite_conds(text: str) -> tuple[str, int]:
    out: list[str] = []
    pos = 0
    count = 0
    n = len(text)
    while found := _NEXT_COND.search(text, pos):
        out.append(text[pos:found.start()])
        pos = found.start()
        if found.group() != "(":
            nxt = _skip_string_or_comment(text, pos)
            out.append(text[pos:nxt])
            pos = nxt
            continue
        match = _COND_HEAD.match(text, pos)
        if not match:
            out.append("(")
            pos += 1
            continue
        head_end = match.end()
        expr_start = head_end
        while expr_start < n and text[expr_start].isspace():
            expr_start += 1
        depth = 0
        scan = expr_start
        spec_start = None
        while scan < n:
            c = text[scan]
            if c == '"' or (c == "/" and scan + 1 < n and text[scan + 1] in "/*"):
                scan = _skip_string_or_comment(text, scan)
                continue
            if c == "(":
                if depth == 0:
                    kw = _SDF_KEYWORD.match(text, scan)
                    if kw and kw.group(1) in _SDF_COND_TARGETS:
                        spec_start = scan
                        break
                depth += 1
            elif c == ")":
                if depth == 0:
                    break
                depth -= 1
            scan += 1
        if spec_start is None:
            out.append(text[pos:head_end])
            pos = head_end
            continue
        expr_end = spec_start
        while expr_end > expr_start and text[expr_end - 1].isspace():
            expr_end -= 1
        raw_expr = text[expr_start:expr_end]
        if not raw_expr:
            out.append(text[pos:spec_start])
            pos = spec_start
            continue
        fixed_expr = _cond_expr(raw_expr)
        wrapped = fixed_expr if _is_fully_wrapped(fixed_expr) else f"({fixed_expr})"
        if wrapped != raw_expr:
            count += 1
        out.append(text[pos:expr_start])
        out.append(wrapped)
        out.append(text[expr_end:spec_start])
        pos = spec_start
    out.append(text[pos:])
    return "".join(out), count


_CELL_START = re.compile(r"\(\s*CELL\b")
_DELAY = r"\(\s*[-+0-9.eE:]*\s*\)"
_IOPATH = re.compile(rf"(?:\(\s*COND\s(?P<cond>(?:(?!\(\s*IOPATH\b).)*))?\(\s*IOPATH\s+(?P<pins>(?:\([^()]*\)|[^\s()]+)\s+[^\s()]+)"
                     rf"(?P<delays>(?:\s*{_DELAY})+)", re.S)


def _outer(triples: list[str]) -> str:
    """The min:typ:max triple that spans every given one: the smallest minimum and the largest maximum."""
    rows = [t.strip("() \t\r\n").split(":") for t in triples]
    rows = [r if len(r) == 3 else r * 3 for r in rows if any(r)]
    if not rows:
        return "()"
    pick = lambda column, choose: choose((r[column] for r in rows if r[column]), key=float, default="")  # noqa: E731
    return f"({pick(0, min)}:{pick(1, max)}:{pick(2, max)})"


def _merge_repeated_paths(text: str) -> tuple[str, int]:
    """Give IOPATHs repeated for the same pins and condition in one cell the outer delays of all of them.

    OpenSTA writes one IOPATH per timing arc, so an XOR gets two for the same pins (rising and falling input) with
    nothing to tell them apart. Icarus keeps the last one, which may be the faster. The late delay becomes the
    largest and the early delay the smallest, so a simulation is never more optimistic than the STA.
    """
    out: list[str] = []
    merged = 0
    starts = [m.start() for m in _CELL_START.finditer(text)]
    out.append(text[:starts[0]] if starts else text)
    for begin, end in zip(starts, [*starts[1:], len(text)]):
        cell = text[begin:end]
        groups: dict[tuple, list[re.Match]] = {}
        for match in _IOPATH.finditer(cell):
            delays = re.findall(_DELAY, match["delays"])
            key = (" ".join((match["cond"] or "").split()), " ".join(match["pins"].split()), len(delays))
            groups.setdefault(key, []).append(match)
        edits = []
        for matches in groups.values():
            if len(matches) < 2:
                continue
            columns = zip(*(re.findall(_DELAY, m["delays"]) for m in matches))
            delays = " " + " ".join(_outer(list(column)) for column in columns)
            edits += [(*m.span("delays"), delays) for m in matches]
            merged += 1
        for start, stop, delays in sorted(edits, reverse=True):
            cell = cell[:start] + delays + cell[stop:]
        out.append(cell)
    return "".join(out), merged


def icarus_sdf(source: Path, destination: Path) -> dict:
    """Copy an SDF for Icarus: parenthesize COND expressions, use && and || in them, and merge repeated paths.

    OpenSTA writes ``(COND B1 == 1'b0`` and ``A1 == 1'b0 & A2 == 1'b0``; Icarus accepts only a parenthesized
    expression and stops annotating after a few errors. Other delays and paths are copied unchanged.
    """
    text = source.read_text(encoding="utf-8", errors="replace")
    _check_paren_balance(text)
    fixed, count = _rewrite_conds(text)
    fixed, merged = _merge_repeated_paths(fixed)
    _check_paren_balance(fixed)
    destination.write_text(fixed, encoding="utf-8")
    return {"source": str(source), "source_sha256": sha256_file(source), "copy": str(destination),
            "copy_sha256": sha256_file(destination), "conditions_rewritten": count, "repeated_paths_merged": merged}


def _skip_blank(text: str, pos: int) -> int:
    while pos < len(text):
        if text[pos].isspace():
            pos += 1
        elif text.startswith(("//", "/*"), pos):
            pos = _skip_string_or_comment(text, pos)
        else:
            break
    return pos


def _edge_path_end(text: str, pos: int) -> int | None:
    """End of an ``ifnone (posedge|negedge ...) = ...;`` path whose keyword ends at ``pos``; None for other paths."""
    pos = _skip_blank(text, pos)
    if not text.startswith("(", pos) or not _EDGE.match(text, _skip_blank(text, pos + 1)):
        return None
    depth = 0
    while found := _NEXT_PATH_END.search(text, pos):
        pos = found.end()
        if found.group() == "(":
            depth += 1
        elif found.group() == ")":
            depth -= 1
            if depth < 0:
                break
        elif found.group() == ";":
            if depth == 0:
                return pos
        else:
            pos = _skip_string_or_comment(text, found.start())
    raise ValueError("unterminated or unbalanced edge ifnone path")


_NEXT_SCOPE = re.compile(rf"{_SKIPPABLE}|(?<![\w$])(?:specify|endspecify)\b")
_PATH_PINS = re.compile(r"\(\s*(?:(?:posedge|negedge)\s+)?([^()]*?)\s*[-+]?\s*[=*]>\s*\(?\s*([^():]*?)\s*(?:[-+]?:|\))", re.S)


def _blank_comments(text: str) -> str:
    out: list[str] = []
    pos = 0
    while found := re.compile(_SKIPPABLE).search(text, pos):
        end = _skip_string_or_comment(text, found.start())
        out += [text[pos:found.start()], text[found.start():end] if found.group() == '"' else " "]
        pos = end
    return "".join(out) + text[pos:]


def _path_pins(path: str) -> set[tuple[str, str]]:
    """(input, output) pairs of the module paths in ``path``."""
    return {(a.strip(), b.strip()) for sources, sinks in _PATH_PINS.findall(_blank_comments(path))
            for a in sources.split(",") for b in sinks.split(",")}


def _strip_specify(block: str) -> tuple[str, int, int]:
    """Rewrite the edge-sensitive ifnone paths of one specify block; return it with the removed and kept counts."""
    pieces: list[tuple[str, bool]] = []   # (text, is an edge ifnone path)
    pos = last = 0
    while found := _NEXT_IFNONE.search(block, pos):
        if found.group() != "ifnone":
            pos = _skip_string_or_comment(block, found.start())
            continue
        end = _edge_path_end(block, found.end())
        if end is None:
            pos = found.end()
            continue
        pieces += [(block[last:found.start()], False), (block[found.end():end], True)]
        pos = last = end
    pieces.append((block[last:], False))
    others = _path_pins("".join(text for text, edge in pieces if not edge))
    out, removed, kept = [], 0, 0
    for text, edge in pieces:
        if edge and _path_pins(text) and not _path_pins(text) & others:
            kept += 1    # no conditional path competes, so "ifnone" says nothing: the same path without it
        elif edge:
            removed += 1
            continue
        out.append(text)
    return "".join(out), removed, kept


def _strip_edge_ifnone(text: str) -> tuple[str, int, int]:
    out: list[str] = []
    pos = removed = kept = 0
    start = None
    scan = 0
    while found := _NEXT_SCOPE.search(text, scan):
        if found.group() not in ("specify", "endspecify"):
            scan = _skip_string_or_comment(text, found.start())
            continue
        scan = found.end()
        if found.group() == "specify":
            start = found.end()
        elif start is not None:
            block, gone, stay = _strip_specify(text[start:found.start()])
            out += [text[pos:start], block]
            pos, start, removed, kept = found.start(), None, removed + gone, kept + stay
    if start is not None:
        raise ValueError("specify block without endspecify")
    out.append(text[pos:])
    return "".join(out), removed, kept


def icarus_cell_models(source: Path, destination: Path) -> dict:
    """Copy cell models without the edge-sensitive ifnone paths Icarus rejects; return the record.

    Such a path is the default when no conditional path applies. It is removed where the cell has other paths between
    the same pins, and written without ``ifnone`` where it has none (GF180MCU's XOR and adder cells).

    Models without any `timescale (GF180MCU) get 1ns/1ps, the unit of their placeholder path delays. Icarus would
    otherwise take those delays as seconds and round every SDF delay to zero.
    """
    text = source.read_text(encoding="utf-8", errors="replace")
    cleaned, removed, kept = _strip_edge_ifnone(text)
    add_timescale = not re.search(r"^[ \t]*`timescale\b", cleaned, re.M)
    if add_timescale:
        cleaned = "`timescale 1ns/1ps\n" + cleaned
    destination.write_text(cleaned, encoding="utf-8")
    return {"source": str(source), "source_sha256": sha256_file(source), "copy": destination.name,
            "copy_sha256": sha256_file(destination), "removed_edge_ifnone_paths": removed,
            "unconditional_edge_paths": kept, "timescale_added": add_timescale}


def icarus_netlist(source: Path, destination: Path) -> dict:
    """Copy a routed netlist with its internal vectors split into scalar wires.

    Icarus can miss the wire delay of a bit whose vector is only partly driven ("Could not find intermodpath").
    Only declarations and bit-select names change; ports keep their vectors.
    """
    text = source.read_text(encoding="utf-8", errors="replace")
    uncommented = re.sub(r"//[^\n]*", "", text)
    ports: set[str] = set()
    for match in re.finditer(
        r"\b(?:input|output|inout)\b(?:\s+(?:wire|reg|logic|signed))*\s*(?:\[[^]]*\]\s*)?"
        r"([^;)]+?)(?=[;)]|\b(?:input|output|inout)\b)",
        uncommented,
    ):
        for part in match.group(1).split(","):
            ident = re.match(r"\s*(\\\S+|[A-Za-z_][A-Za-z0-9_$]*)", part)
            if ident:
                ports.add(ident.group(1))
    decls = re.findall(r"^(\s*wire \[(\d+):(\d+)\] (\\\S+|\w+) ?;)$", text, re.M)
    name_counts: dict[str, int] = {}
    for _, _, _, name in decls:
        name_counts[name] = name_counts.get(name, 0) + 1
    split = 0
    for whole, hi, lo, name in decls:
        if name in ports or name_counts[name] > 1:
            continue
        base = name.lstrip("\\")
        bits = range(min(int(hi), int(lo)), max(int(hi), int(lo)) + 1)
        if re.search(rf"\\{re.escape(base)}\[\d+\]\s", text):
            continue  # colliding escaped scalar wire name
        uses = re.compile(re.escape(name) + (r" \[(\d+)\]" if name.startswith("\\") else r"\[(\d+)\]"))
        if not name.startswith("\\"):
            uses = re.compile(r"(?<![\w$\\.])" + uses.pattern)
        indices = [int(m.group(1)) for m in uses.finditer(text)]
        if any(idx not in bits for idx in indices):
            continue  # out-of-range bit select
        body = text.replace(whole, "\n".join(f" wire \\{base}[{b}] ;" for b in bits), 1)
        body = uses.sub(lambda m: f"\\{base}[{m.group(1)}] ", body)
        whole_use = (
            r"(?<![\w$\\.])" + re.escape(name) + r"(?=\s|$)"
            if name.startswith("\\")
            else r"(?<![\w$\\.])" + re.escape(name) + r"(?![\w$])"
        )
        if re.search(whole_use, body):
            continue  # used whole or part-selected somewhere: leave this vector alone
        text, split = body, split + 1
    destination.write_text(text, encoding="utf-8")
    return {"source": source.name, "source_sha256": sha256_file(source), "copy": destination.name,
            "copy_sha256": sha256_file(destination), "vectors_split": split}


def _identifier_path(text: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*(\.[A-Za-z_][A-Za-z0-9_$]*)+", text))


def helper_module(instance: str, sdf: SdfRun | None, clock: str, outputs: tuple[str, ...],
                  sdf_scope: str | None = None) -> str:
    """SDF annotation plus the delay probe, bound to the DUT by hierarchical names.

    ``sdf_scope`` is the instance the SDF describes when it is not the DUT itself,
    such as the routed core inside a pad stand-in shell.
    """
    scope = sdf_scope or instance
    if not _identifier_path(scope):
        raise ValueError(f"unsupported SDF scope: {scope!r}")
    if not _identifier_path(instance) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", clock):
        raise ValueError(f"unsupported DUT path or clock name: {instance!r} {clock!r}")
    if any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", o) for o in outputs) or not outputs:
        raise ValueError("probe needs plain output port names")
    lines = ["`timescale 1ns/1ps", "module chipauto_helper;"]
    if sdf:
        path = Path(sdf.path).as_posix()  # Verilog strings: forward slashes on every OS
        if '"' in path or "\\" in path:
            raise ValueError(f"SDF path not safe for Verilog: {path}")
        lines.append(f'  initial $sdf_annotate("{path}", {scope});')
    watched = " or ".join(f"{instance}.{o}" for o in outputs)
    lines += [
        "  realtime edge_t = -1.0, min_d = 0.0;",
        "  integer changes = 0;",
        f"  always @(posedge {instance}.{clock}) edge_t = $realtime;",
        f"  always @({watched}) if (edge_t >= 0.0) begin",
        "    if (changes == 0 || $realtime - edge_t < min_d) min_d = $realtime - edge_t;",
        "    changes = changes + 1; end",
        f'  final $display("{PROBE} changes=%0d min_delay_ps=%0d", changes, changes ? $rtoi(min_d * 1000.0) : -1);',
        "endmodule",
    ]
    return "\n".join(lines) + "\n"


DELAY_CHOICE = {"min": "-Tmin", "typ": "-Tmax", "max": "-Tmax"}


def run_case(stage_dir: Path, label: str, iverilog: Path, vvp: Path, files: list[Path], tops: list[str],
             helper: str | None = None, timeout_s: float = 600, sdf_kind: str | None = None,
             include_dirs: Sequence[Path] = (), defines: Sequence[str] = ()) -> dict:
    """Compile and run one simulation; return counts and what went wrong, if anything."""
    folder = stage_dir / label
    folder.mkdir(parents=True)
    sources = [str(f) for f in files]
    if helper:
        (folder / "chipauto_helper.v").write_text(helper, encoding="utf-8")
        sources.append(str(folder / "chipauto_helper.v"))
        tops = [*tops, "chipauto_helper"]
    tool_dirs = list(dict.fromkeys((str(Path(iverilog).parent), str(Path(vvp).parent))))
    if os.name == "nt":
        base_path = os.environ.get("PATH", "")
        path_val = os.pathsep.join(d for d in (*tool_dirs, base_path) if d)
    else:
        path_val = os.pathsep.join((*tool_dirs, "/usr/bin", "/bin"))
    env = {"PATH": path_val, "LANG": "C.UTF-8"}
    timing = ["-gspecify", "-ginterconnect", DELAY_CHOICE[sdf_kind]] if sdf_kind else ["-gno-specify"]
    includes = [f"-I{Path(d)}" for d in include_dirs]
    define_flags = [f"-D{d}" for d in defines]
    compiled = run_command([str(iverilog), "-g2012", *timing, "-o", str(folder / "sim.vvp"),
                            *(a for t in tops for a in ("-s", t)), *includes, *define_flags, *sources], folder, 300, env, log_prefix="compile")
    out: dict = {"label": label, "folder": folder, "log": None}
    if not compiled.succeeded:
        out["log"] = Path(compiled.stderr_log)
        said = out["log"].read_text(encoding="utf-8", errors="replace").strip().splitlines() if out["log"].is_file() else []
        out["error"] = f"compile exit {compiled.returncode}" + (f" ({said[0][:160]})" if said else "")
        return out
    run = run_command([str(vvp), "-n", str(folder / "sim.vvp")], folder, timeout_s, env, log_prefix="sim")
    log = Path(run.stdout_log)
    err_log = Path(run.stderr_log)
    out["log"] = log
    text = log.read_text(encoding="utf-8", errors="replace") if log.is_file() else ""
    err_text = err_log.read_text(encoding="utf-8", errors="replace") if err_log.is_file() else ""
    combined = text + ("\n" + err_text if err_text else "")
    if not run.succeeded:
        out["error"] = "timed out" if run.timed_out else f"simulation exit {run.returncode}"
        return out
    out["passes"] = len(re.findall(r"^PASS:", text, re.M))
    out["fails"] = len(re.findall(r"^FAIL:", text, re.M))
    out["sdf_errors"] = re.findall(r"^SDF ERROR:.*$", combined, re.M)
    out["sdf_unmatched"] = re.findall(
        r"^(?:SDF WARNING:.*(?:[Uu]nable to find|[Uu]nable to match|[Cc]ouldn't find|no match|not found|[Nn]o such|does not exist)|WARNING:.*\$sdf_annotate).*$",
        combined,
        re.M,
    )
    out["sdf_timingchecks_ignored"] = len(re.findall(r"^SDF WARNING:.*TIMINGCHECK not supported", combined, re.M))
    probe = re.search(rf"^{PROBE} changes=(\d+) min_delay_ps=(-?\d+)$", text, re.M)
    out["probe"] = (int(probe.group(1)), int(probe.group(2))) if probe else None
    if out["passes"] + out["fails"] == 0:
        out["error"] = "printed no PASS/FAIL lines"
    return out


def assess_tests(ev: Evidence, check: str, cases: list[dict], expected: int,
                 parameter_overrides: Mapping[str, Any] | None = None) -> CheckResult:
    """One check over several runs of the same tests: every run must pass every expected case."""
    if not cases:
        return not_run(check, "no runs")
    logs = [c["log"] for c in cases if c.get("log") and Path(c["log"]).is_file()]
    broken = [f"{c['label']}: {c['error']}" for c in cases if c.get("error")]
    if broken:
        return not_run(check, "; ".join(broken))
    if parameter_overrides:
        param_problems = []
        for c in cases:
            log = Path(c["log"]) if c.get("log") else None
            text = log.read_text(encoding="utf-8", errors="replace") if log and log.is_file() else ""
            problems = parameter_override_problems(text, parameter_overrides["parameters"], parameter_overrides["port_widths"])
            if problems:
                param_problems.append(f"{c['label']}: {'; '.join(problems)}")
        if param_problems:
            return not_run(check, "; ".join(param_problems))
    bad = [f"{c['label']}: {c['passes']} PASS, {c['fails']} FAIL of {expected}" for c in cases
           if c["fails"] or c["passes"] != expected]
    return ev.result(check, not bad, "; ".join(bad) or f"{expected} cases pass in {len(cases)} run(s): "
                     + ", ".join(c["label"] for c in cases), logs)


def assess_probe(ev: Evidence, plain: dict, sdf_cases: list[dict]) -> CheckResult:
    """Delays are applied: outputs move at the edge without SDF and strictly after it with each SDF."""
    check = "sdf_annotation_probe"
    for case in (plain, *sdf_cases):
        if case.get("error") or case.get("probe") is None:
            return not_run(check, f"{case['label']}: probe did not report ({case.get('error', 'no probe line')})")
    logs = [c["log"] for c in (plain, *sdf_cases) if c.get("log") and Path(c["log"]).is_file()]
    if len(logs) != 1 + len(sdf_cases):
        return not_run(check, "probe log files missing")
    changes, zero = plain["probe"]
    if changes <= 0:
        return not_run(check, "no DUT output changed after a clock edge; the probe cannot tell")
    if zero != 0:
        return not_run(check, f"without SDF the earliest output change is {zero} ps after an edge; the probe cannot tell")
    problems = []
    for case in sdf_cases:
        if case["sdf_errors"] or case["sdf_unmatched"]:
            problems.append(f"{case['label']}: {(case['sdf_errors'] + case['sdf_unmatched'])[0]}")
        elif case["probe"][0] <= 0:
            problems.append(f"{case['label']}: no DUT output changed after a clock edge")
        elif case["probe"][1] <= 0:
            problems.append(f"{case['label']}: outputs still change at the clock edge, so delays were not applied")
    summary = ", ".join(f"{c['label']} {c['probe'][1]} ps" for c in sdf_cases)
    ignored = sdf_cases[0].get("sdf_timingchecks_ignored", 0) if sdf_cases else 0
    return ev.result(check, not problems, "; ".join(problems) or
                     f"earliest output change after an edge: no SDF 0 ps, {summary}; {ignored} SDF timing checks ignored by Icarus (STA covers them)",
                     logs)


def status_open(checks: list[CheckResult], ids: tuple[str, ...]) -> list[str]:
    return [c.id for c in checks if c.id in ids and c.status not in (CheckStatus.PASS, CheckStatus.FAIL)]
