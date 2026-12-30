"""RTL parameter overrides for Icarus Verilog without changing staged source bytes.

Icarus Verilog only accepts `-P` overrides for parameters of a compilation
toplevel, so a testbench that instantiates the design by its own module name
with no parameter list would silently simulate the design's defaults.  This
module keeps every staged RTL file untouched on disk and builds a renamed copy
of the single file defining the design module alongside a generated wrapper
carrying the design's own name and elaborated ports.

The wrapper instantiates the renamed module with named parameter overrides
`#(.NAME(value), ...)` — which Icarus rejects at elaboration time if a name
is missing or is a `localparam` — and emits an `initial` check that compares
every parameter value with `===` and every port width with `$bits(...)`.  A
caller reads those lines from the simulation log with
`parameter_override_problems` to catch silent width truncation, internal
`defparam` overrides, port width mismatches or a run that never executed the
check.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path, PurePosixPath
import re
from typing import Any, Mapping, Sequence

from chipauto.runner.execution import sha256_file
from chipauto.stages.evidence import EvidenceError

IMPL_SUFFIX = "__chipauto_impl"
IMPL_INSTANCE = "u_chipauto_impl"
PARAM_RECORD = "CHIPAUTO_PARAM"
PORT_RECORD = "CHIPAUTO_PARAM_PORT"
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*\Z")
_TOKEN = re.compile(
    r"//[^\n]*"
    r"|/\*.*?\*/"
    r'|"(?:\\.|[^"\\\n])*"'
    r"|\\[^\s]+"
    r"|`[A-Za-z_][A-Za-z0-9_$]*"
    r"|\(\*|\*\)"
    r"|[A-Za-z_][A-Za-z0-9_$]*"
    r"|\S",
    flags=re.S,
)
_PREPROC_PUSH = frozenset({"`ifdef", "`ifndef"})
_PREPROC_POP = "`endif"
_MODULE_KEYWORDS = frozenset({"module", "macromodule"})


@dataclass(frozen=True)
class ParameterPlan:
    """Files and verification expectations for a parameterized RTL compile."""

    sources: tuple[str, ...]
    generated: dict[str, str]
    impl_module: str | None
    impl_instance: str | None
    wrapper_path: str | None
    renamed_source: str | None
    renamed_path: str | None
    parameters: dict[str, int | str]
    port_widths: dict[str, int]


@dataclass(frozen=True)
class _Tok:
    kind: str  # "ident", "punct", "directive", "escaped"
    value: str
    start: int
    end: int


def _tokenize(text: str) -> tuple[list[_Tok], set[str], list[str]]:
    """Lex Verilog into significant tokens, plus all identifier spellings and define bodies."""
    tokens: list[_Tok] = []
    identifiers: set[str] = set()
    define_bodies: list[str] = []
    pos = 0
    length = len(text)
    in_attr = 0

    def line_end_with_continuations(index: int) -> int:
        while index < length:
            nl = text.find("\n", index)
            if nl == -1:
                return length
            prev = nl - 1
            if prev >= 0 and text[prev] == "\r":
                prev -= 1
            if prev >= 0 and text[prev] == "\\":
                index = nl + 1
                continue
            return nl + 1
        return length

    while pos < length:
        match = _TOKEN.search(text, pos)
        if match is None:
            break
        raw = match.group(0)
        start, end = match.start(), match.end()
        pos = end

        if raw.startswith("//") or raw.startswith("/*"):
            continue
        if raw.startswith('"'):
            tokens.append(_Tok("string", raw, start, end))
            continue
        if raw == "(*":
            in_attr += 1
            continue
        if raw == "*)":
            if in_attr > 0:
                in_attr -= 1
            continue
        if in_attr > 0:
            continue
        if raw.startswith("`"):
            if raw == "`define":
                body_end = line_end_with_continuations(end)
                define_bodies.append(text[end:body_end])
                pos = body_end
                continue
            tokens.append(_Tok("directive", raw, start, end))
            continue
        if raw.startswith("\\"):
            tokens.append(_Tok("escaped", raw, start, end))
            continue
        if raw[0].isalpha() or raw[0] == "_":
            tokens.append(_Tok("ident", raw, start, end))
            identifiers.add(raw)
            continue
        tokens.append(_Tok("punct", raw, start, end))

    return tokens, identifiers, define_bodies


def _safe_filename(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", name)


def _format_literal(name: str, value: Any) -> str:
    """Render an integer or single-line printable ASCII string as a Verilog literal."""
    if isinstance(value, bool):
        raise EvidenceError(f"parameter {name!r} must be an integer or string, not bool")
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        if any(ord(ch) < 0x20 or ord(ch) > 0x7E for ch in value):
            raise EvidenceError(f"string parameter {name!r} contains non-printable or non-ASCII characters")
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    raise EvidenceError(f"parameter {name!r} must be an integer or string, got {type(value).__name__}")


def _parse_ports(ports: Mapping[str, Mapping[str, Any]]) -> tuple[list[str], list[str], dict[str, int]]:
    """Build wrapper port declarations, connections and expected widths from elaborated ports."""
    declarations: list[str] = []
    connections: list[str] = []
    widths: dict[str, int] = {}

    for name, port in ports.items():
        if not isinstance(name, str) or not _IDENTIFIER.fullmatch(name):
            raise EvidenceError(f"elaborated port name {name!r} is not a simple Verilog identifier")
        if not isinstance(port, Mapping):
            raise EvidenceError(f"elaborated port {name!r} must be a mapping")
        direction = port.get("direction")
        canonical = port.get("canonical_bits")
        if direction not in ("input", "output", "inout") or not isinstance(canonical, list) or not canonical:
            raise EvidenceError(f"elaborated port {name!r} has an unsupported direction or missing bits")
        if canonical == [name]:
            declarations.append(f"{direction} {name}")
            width = 1
        else:
            indices: list[int] = []
            for bit in canonical:
                if not isinstance(bit, str):
                    raise EvidenceError(f"elaborated port {name!r} has a non-string bit {bit!r}")
                match = re.fullmatch(rf"{re.escape(name)}\[(\d+)\]", bit)
                if match is None:
                    raise EvidenceError(f"elaborated port {name!r} has an unsupported bit {bit!r}")
                indices.append(int(match.group(1)))
            if len(set(indices)) != len(indices):
                raise EvidenceError(f"elaborated port {name!r} repeats a bit index")
            low, high = min(indices), max(indices)
            if sorted(indices) != list(range(low, high + 1)):
                raise EvidenceError(f"elaborated port {name!r} is not a contiguous bus")
            declarations.append(f"{direction} [{high}:{low}] {name}")
            width = high - low + 1
        connections.append(f".{name}({name})")
        widths[name] = width

    return declarations, connections, widths


def _check_macro_bodies(define_bodies: Sequence[str], top: str, path: str) -> None:
    """Refuse macro definitions that appear to emit or declare the top module."""
    top_pat = re.compile(rf"(?<![A-Za-z0-9_$]){re.escape(top)}(?![A-Za-z0-9_$])")
    mod_pat = re.compile(r"\b(?:module|macromodule)\b")
    for body in define_bodies:
        stripped = re.sub(r"//[^\n]*|/\*.*?\*/|\"(?:\\.|[^\"\\\n])*\"", " ", body, flags=re.S)
        if mod_pat.search(stripped) and top_pat.search(stripped):
            raise EvidenceError(f"macro in {path} references module keyword and top {top!r}")


def _skip_balanced_parens(tokens: Sequence[_Tok], index: int) -> int:
    """Return index just past the matching `)` starting at `(`, or len(tokens) if unclosed."""
    depth = 0
    while index < len(tokens):
        if tokens[index].kind == "punct" and tokens[index].value == "(":
            depth += 1
        elif tokens[index].kind == "punct" and tokens[index].value == ")":
            depth -= 1
            if depth == 0:
                return index + 1
        index += 1
    return index


def _looks_like_instantiation(tokens: Sequence[_Tok], index: int) -> bool:
    """True when `tokens[index]` (an identifier matching top) heads a module instantiation."""
    next_index = index + 1
    if next_index >= len(tokens):
        return False
    nxt = tokens[next_index]
    if nxt.kind == "punct" and nxt.value == "#":
        after = next_index + 1
        if after < len(tokens) and tokens[after].kind == "punct" and tokens[after].value == "(":
            after = _skip_balanced_parens(tokens, after)
            if after < len(tokens) and tokens[after].kind in ("ident", "escaped"):
                return True
        return False
    if nxt.kind in ("ident", "escaped"):
        after = next_index + 1
        if after < len(tokens) and tokens[after].kind == "punct" and tokens[after].value == "[":
            while after < len(tokens) and not (tokens[after].kind == "punct" and tokens[after].value == "]"):
                after += 1
            after += 1
        return after < len(tokens) and tokens[after].kind == "punct" and tokens[after].value == "("
    return False


def _scan_file(
    path: str,
    text: str,
    top: str,
    *,
    allow_definition: bool,
) -> tuple[list[tuple[int, int]], int, set[str]]:
    """Find rename spans and definition count for `top` in one file, refusing unsafe constructs."""
    tokens, identifiers, define_bodies = _tokenize(text)
    _check_macro_bodies(define_bodies, top, path)

    spans: list[tuple[int, int]] = []
    def_count = 0
    cond_depth = 0
    current_module: str | None = None
    i = 0
    count = len(tokens)

    while i < count:
        tok = tokens[i]
        if tok.kind == "directive":
            if tok.value in _PREPROC_PUSH:
                cond_depth += 1
            elif tok.value == _PREPROC_POP:
                cond_depth = max(0, cond_depth - 1)
            i += 1
            continue

        if tok.kind == "ident" and tok.value == "bind":
            if i + 1 < count and tokens[i + 1].kind == "ident" and tokens[i + 1].value == top:
                raise EvidenceError(f"{path} uses SystemVerilog bind targeting {top!r}")

        if tok.kind == "ident" and tok.value == "extern":
            if (i + 2 < count and tokens[i + 1].kind == "ident"
                    and tokens[i + 1].value in _MODULE_KEYWORDS
                    and tokens[i + 2].kind == "ident" and tokens[i + 2].value == top):
                raise EvidenceError(f"{path} declares extern module {top!r}")

        if tok.kind == "ident" and tok.value in _MODULE_KEYWORDS:
            name_idx = i + 1
            if name_idx < count and tokens[name_idx].kind == "ident" and tokens[name_idx].value in ("automatic", "static"):
                name_idx += 1
            if name_idx >= count or tokens[name_idx].kind not in ("ident", "escaped"):
                raise EvidenceError(f"{path} has a module declaration without a simple identifier name")
            mod_name = tokens[name_idx].value
            if current_module is not None:
                raise EvidenceError(f"{path} nests module {mod_name!r} inside {current_module!r}")
            current_module = mod_name
            if mod_name == top:
                if not allow_definition:
                    raise EvidenceError(f"top module {top!r} is defined in include file {path}")
                if cond_depth > 0:
                    raise EvidenceError(f"top module {top!r} in {path} is inside a conditional compilation block")
                def_count += 1
                if def_count > 1:
                    raise EvidenceError(f"top module {top!r} is defined more than once in {path}")
                spans.append((tokens[name_idx].start, tokens[name_idx].end))
            i = name_idx + 1
            continue

        if tok.kind == "ident" and tok.value == "endmodule":
            if current_module == top:
                if (i + 2 < count and tokens[i + 1].kind == "punct" and tokens[i + 1].value == ":"
                        and tokens[i + 2].kind == "ident"):
                    label = tokens[i + 2]
                    if label.value != top:
                        raise EvidenceError(
                            f"{path} ends module {top!r} with mismatched label {label.value!r}"
                        )
                    spans.append((label.start, label.end))
                    i += 3
                    current_module = None
                    continue
            current_module = None
            i += 1
            continue

        if tok.kind == "ident" and tok.value == top and _looks_like_instantiation(tokens, i):
            raise EvidenceError(f"{path} instantiates top module {top!r} inside the design sources")

        i += 1

    if current_module == top:
        raise EvidenceError(f"{path} defines top module {top!r} without a closing endmodule")

    return spans, def_count, identifiers


def _apply_replacements(text: str, spans: Sequence[tuple[int, int]], replacement: str) -> str:
    parts: list[str] = []
    cursor = 0
    for start, end in sorted(spans):
        parts.append(text[cursor:start])
        parts.append(replacement)
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts)


def _renamed_sibling_path(original: str, existing: Mapping[str, str]) -> str:
    """Place the renamed copy beside the staged source so relative `include still resolves."""
    posix = PurePosixPath(original)
    stem, suffix = posix.stem, posix.suffix or ".v"
    candidate = str(posix.with_name(f"{stem}.chipauto_impl{suffix}"))
    if candidate in existing:
        raise EvidenceError(f"renamed source path {candidate!r} collides with an existing source")
    return candidate


def _wrapper_text(
    top: str,
    impl_module: str,
    impl_instance: str,
    declarations: Sequence[str],
    connections: Sequence[str],
    parameters: Mapping[str, int | str],
    port_widths: Mapping[str, int],
) -> str:
    param_lines = [f"    .{name}({_format_literal(name, value)})" for name, value in parameters.items()]
    lines = [
        f"// Generated by ChipAuto: {top} with project parameter overrides for RTL simulation.",
        f"module {top}({', '.join(declarations)});",
        f"  {impl_module} #(",
        ",\n".join(param_lines),
        f"  ) {impl_instance}({', '.join(connections)});",
        "  initial begin",
    ]
    for name, value in parameters.items():
        literal = _format_literal(name, value)
        lines.append(f"    if ({impl_instance}.{name} === {literal})")
        lines.append(f'      $display("{PARAM_RECORD} OK {name}");')
        lines.append("    else")
        lines.append(f'      $display("{PARAM_RECORD} MISMATCH {name}");')
    for name, width in port_widths.items():
        lines.append(f"    if ($bits({impl_instance}.{name}) === {width})")
        lines.append(f'      $display("{PORT_RECORD} OK {name}");')
        lines.append("    else")
        lines.append(f'      $display("{PORT_RECORD} MISMATCH {name}");')
    lines.append("  end")
    lines.append("endmodule")
    return "\n".join(lines) + "\n"


def apply_parameter_overrides(
    sources: Mapping[str, str],
    top: str,
    parameters: Mapping[str, int | str],
    ports: Mapping[str, Mapping[str, Any]],
    *,
    include_texts: Mapping[str, str] | None = None,
) -> ParameterPlan:
    """Build a wrapper and renamed copy so Icarus applies `parameters` to `top`.

    This function performs no filesystem I/O.  The original staged source stays
    unchanged on disk; the caller writes each entry of `plan.generated` and
    compiles `plan.sources`.
    """
    if not isinstance(top, str) or not _IDENTIFIER.fullmatch(top):
        raise EvidenceError(f"top module name {top!r} is not a simple Verilog identifier")
    if not parameters:
        return ParameterPlan(
            sources=tuple(sources),
            generated={},
            impl_module=None,
            impl_instance=None,
            wrapper_path=None,
            renamed_source=None,
            renamed_path=None,
            parameters={},
            port_widths={},
        )

    normalized_params: dict[str, int | str] = {}
    for name in sorted(parameters):
        if not isinstance(name, str) or not _IDENTIFIER.fullmatch(name):
            raise EvidenceError(f"parameter name {name!r} is not a simple Verilog identifier")
        value = parameters[name]
        _format_literal(name, value)
        normalized_params[name] = value

    declarations, connections, port_widths = _parse_ports(ports)
    overlap = set(normalized_params) & set(port_widths)
    if overlap:
        raise EvidenceError(f"parameter name collides with elaborated port: {', '.join(sorted(overlap))}")

    impl_module = f"{top}{IMPL_SUFFIX}"
    impl_instance = IMPL_INSTANCE
    if impl_instance in port_widths or impl_instance in normalized_params:
        raise EvidenceError(f"wrapper instance name {impl_instance!r} collides with a port or parameter")

    found: list[tuple[str, list[tuple[int, int]]]] = []
    all_identifiers: set[str] = set()

    for path, text in sources.items():
        spans, def_count, identifiers = _scan_file(path, text, top, allow_definition=True)
        all_identifiers |= identifiers
        if def_count:
            found.append((path, spans))

    for path, text in (include_texts or {}).items():
        _, _, identifiers = _scan_file(path, text, top, allow_definition=False)
        all_identifiers |= identifiers

    if impl_module in all_identifiers:
        raise EvidenceError(f"generated implementation module name {impl_module!r} already appears in the sources")
    if not found:
        raise EvidenceError(f"top module {top!r} definition was not found in the staged sources")
    if len(found) > 1:
        names = ", ".join(path for path, _ in found)
        raise EvidenceError(f"top module {top!r} is defined in multiple staged sources: {names}")

    renamed_source, spans = found[0]
    renamed_path = _renamed_sibling_path(renamed_source, sources)
    renamed_text = _apply_replacements(sources[renamed_source], spans, impl_module)

    wrapper_path = f"work/params/{_safe_filename(top)}_wrapper.v"
    if wrapper_path in sources or wrapper_path == renamed_path:
        raise EvidenceError(f"generated wrapper path {wrapper_path!r} collides with an existing source")
    wrapper = _wrapper_text(
        top, impl_module, impl_instance, declarations, connections, normalized_params, port_widths,
    )

    compile_sources = tuple(renamed_path if path == renamed_source else path for path in sources) + (wrapper_path,)
    return ParameterPlan(
        sources=compile_sources,
        generated={renamed_path: renamed_text, wrapper_path: wrapper},
        impl_module=impl_module,
        impl_instance=impl_instance,
        wrapper_path=wrapper_path,
        renamed_source=renamed_source,
        renamed_path=renamed_path,
        parameters=normalized_params,
        port_widths=port_widths,
    )


def parameter_override_problems(
    log_text: str,
    parameters: Mapping[str, int | str],
    port_widths: Mapping[str, int],
) -> list[str]:
    """Check simulation log records to prove every parameter override and port width held."""
    if not parameters:
        return []
    param_ok: set[str] = set()
    param_bad: set[str] = set()
    port_ok: set[str] = set()
    port_bad: set[str] = set()

    for raw_line in log_text.splitlines():
        line = raw_line.strip()
        if line.startswith(PARAM_RECORD + " "):
            parts = line.split(" ", 2)
            if len(parts) == 3 and parts[1] == "OK":
                param_ok.add(parts[2])
            elif len(parts) == 3 and parts[1] == "MISMATCH":
                param_bad.add(parts[2])
        elif line.startswith(PORT_RECORD + " "):
            parts = line.split(" ", 2)
            if len(parts) == 3 and parts[1] == "OK":
                port_ok.add(parts[2])
            elif len(parts) == 3 and parts[1] == "MISMATCH":
                port_bad.add(parts[2])

    problems: list[str] = []
    for name in sorted(parameters):
        if name in param_bad:
            problems.append(f"parameter {name!r} did not take the requested value in simulation")
        elif name not in param_ok:
            problems.append(f"simulation reported no verification record for parameter {name!r}")
    for name in sorted(param_bad - set(parameters)):
        problems.append(f"simulation reported unexpected parameter mismatch for {name!r}")

    for name in sorted(port_widths):
        if name in port_bad:
            problems.append(f"port {name!r} width in simulation differed from elaborated width {port_widths[name]}")
        elif name not in port_ok:
            problems.append(f"simulation reported no width verification record for port {name!r}")
    for name in sorted(port_bad - set(port_widths)):
        problems.append(f"simulation reported unexpected port width mismatch for {name!r}")

    return problems


def write_parameter_overrides(
    stage_dir: Path,
    sources: Mapping[str, str],
    top: str,
    parameters: Mapping[str, int | str],
    ports: Mapping[str, Mapping[str, Any]],
    *,
    include_texts: Mapping[str, str] | None = None,
) -> tuple[ParameterPlan, dict[str, str]]:
    """Build and write parameter wrapper files under `stage_dir`, returning `(plan, sha256_map)`."""
    plan = apply_parameter_overrides(sources, top, parameters, ports, include_texts=include_texts)
    hashes: dict[str, str] = {}
    for rel, text in plan.generated.items():
        dest = stage_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text, encoding="utf-8", newline="")
        hashes[rel] = sha256_file(dest)
    return plan, hashes
