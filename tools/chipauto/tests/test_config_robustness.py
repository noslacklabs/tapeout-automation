"""Seeded, deterministic robustness tests for chip.toml and pads.toml loaders.

Mutates a valid synthetic project across dropped keys, duplicates, wrong types,
huge/negative/non-finite numbers, control characters, and malformed TOML/UTF-8.
Every call to load_project or load_pad_map must return a config object or raise
ConfigError (including PadError), never any other exception.
"""

from __future__ import annotations

import scl_standin  # noqa: F401  (sets the stand-in SCL profile)
import copy
from pathlib import Path
import random
import tempfile
import unittest

from chipauto.config.pads import PadConfig, PadError, load_pad_map, validate_pads
from chipauto.config.project import ConfigError, ProjectConfig, load_project
from chipauto.runner.results import CheckStatus
from chipauto.targets.scl_c1d.profile import load_profile


SEED = 20261228

_BASE_CHIP = {
    "schema_version": 1,
    "project": {
        "name": "demo",
        "top": "top",
        "sources": ["rtl/top.v"],
        "include_dirs": ["inc"],
        "defines": ["WIDTH=4"],
        "parameters": {"WIDTH": 4},
        "extra_files": ["extra.txt"],
    },
    "technology": {
        "id": "scl_c1d",
        "frame": "scl-c1d-2mm",
        "profile_version": "0.1.0",
        "top_cell": "DEV_TOP",
        "mode": "development",
        "development_identifiers": True,
    },
    "clock": {
        "port": "clk",
        "period_ns": 100.0,
        "waveform_ns": [0.0, 50.0],
        "transition_ns": 1.0,
        "uncertainty_ns": 0.5,
        "derived_outputs": [{"port": "out_a", "check": "demo.derived"}],
    },
    "reset": {
        "port": "rst",
        "kind": "synchronous",
        "active": "high",
    },
    "io": {
        "corners": ["min", "typ", "max"],
        "inputs": [{"port": "rst", "min_ns": 1.0, "max_ns": 2.0}],
        "outputs": [{"port": "out_a", "min_ns": 1.0, "max_ns": 3.0, "load_pf": 10.0}],
    },
    "pads": {"mapping": "pads.toml"},
    "physical": {
        "route_attempts": 6,
        "density": "uniform",
        "slew_margin": 10.0,
        "cap_margin": 5.0,
        "clock_buffer_distance_um": 200.0,
        "detailed_route_iterations": 40,
        "buffer_inputs": True,
        "synthesis_timeout_seconds": 900.0,
        "pnr_timeout_seconds": 3600.0,
    },
    "hooks": {"cts_clock_gate_isolation": False},
    "build": {"root": "builds", "seed": 1, "threads": 1, "timeout_seconds": 60.0},
    "verification": {
        "required_checks": ["demo.behavior"],
        "optional_checks": [],
        "manual_items": ["Review timing"],
        "data": ["data.txt"],
        "rtl_tests": [
            {
                "testbench": "tb/tb_top.v",
                "expected_passes": 1,
                "instance": "tb_top.dut",
            }
        ],
    },
}

_BASE_PADS = {
    "schema_version": 1,
    "frame": "scl-c1d-2mm",
    "profile_version": "0.1.0",
    "slot": [
        {"slot": 1, "port": "out_a", "pad_cell": "OPAD04", "driver": "INVR04"},
        {"slot": 2, "unused": "shipped-input-pad-open"},
        {"slot": 3, "unused": "shipped-input-pad-open"},
        {"slot": 4, "port": "clk", "pad_cell": "IPAD30", "driver": "none"},
        {"slot": 5, "unused": "shipped-input-pad-open"},
        {"slot": 6, "port": "rst", "pad_cell": "IPAD3D", "driver": "none"},
        {"slot": 7, "unused": "shipped-input-pad-open"},
        {"slot": 8, "unused": "shipped-input-pad-open"},
        {"slot": 9, "unused": "shipped-input-pad-open"},
        {"slot": 10, "unused": "shipped-input-pad-open"},
        {"slot": 11, "unused": "shipped-input-pad-open"},
        {"slot": 12, "unused": "shipped-input-pad-open"},
    ],
}

_COMMON_BAD_VALUES = [
    None,
    True,
    False,
    0,
    -1,
    -9999999999999999999,
    2**63 - 1,
    -2**63,
    -0.0,
    -1.5,
    1e308,
    -1e308,
    float("nan"),
    float("inf"),
    float("-inf"),
    "",
    "   ",
    "a\x00b",
    "a\x01b",
    "a\x07b",
    "a\x08b",
    "a\x0bb",
    "a\x0cb",
    "a\rb",
    "a\nb",
    "a\x1bb",
    "a\x7fb",
    "a\tb",
    "../escape",
    "C:/abs/path",
    "/abs/path",
    [],
    {},
    [1, 2],
    ["a", "a"],
    ["a", 1],
    {"bad": "value"},
    {"\x00": "x"},
    {"A": 1},
    {"A": "\x00"},
]

_PADS_BAD_VALUES = [*_COMMON_BAD_VALUES, 10**400]


def _toml_key(key: str) -> str:
    if key and all(ch.isalnum() or ch in "_-" for ch in key):
        return key
    escaped = (
        key.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\b", "\\b")
        .replace("\t", "\\t")
        .replace("\n", "\\n")
        .replace("\f", "\\f")
        .replace("\r", "\\r")
    )
    return '"' + "".join(
        ch if 0x20 <= ord(ch) <= 0x7E or ord(ch) > 0x7F else f"\\u{ord(ch):04x}"
        for ch in escaped
    ) + '"'


def _toml_val(val) -> str:
    if val is None:
        return '"__NONE__"'
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        if val != val:
            return "nan"
        if val == float("inf"):
            return "inf"
        if val == float("-inf"):
            return "-inf"
        return repr(val)
    if isinstance(val, str):
        out = []
        for ch in val:
            if ch == "\\":
                out.append("\\\\")
            elif ch == '"':
                out.append('\\"')
            elif ch == "\b":
                out.append("\\b")
            elif ch == "\t":
                out.append("\\t")
            elif ch == "\n":
                out.append("\\n")
            elif ch == "\f":
                out.append("\\f")
            elif ch == "\r":
                out.append("\\r")
            elif ord(ch) < 0x20 or ord(ch) == 0x7F:
                out.append(f"\\u{ord(ch):04x}")
            else:
                out.append(ch)
        return '"' + "".join(out) + '"'
    if isinstance(val, list):
        return "[" + ", ".join(_toml_val(v) for v in val) + "]"
    if isinstance(val, dict):
        return "{ " + ", ".join(f"{_toml_key(str(k))} = {_toml_val(v)}" for k, v in val.items()) + " }"
    return repr(val)


def _dump_toml(doc: dict) -> str:
    return "\n".join(f"{_toml_key(str(k))} = {_toml_val(v)}" for k, v in doc.items()) + "\n"


def _make_project(root: Path) -> tuple[Path, Path]:
    (root / "rtl").mkdir(parents=True, exist_ok=True)
    (root / "inc").mkdir(parents=True, exist_ok=True)
    (root / "tb").mkdir(parents=True, exist_ok=True)
    (root / "rtl" / "top.v").write_text(
        "module top(input wire clk, input wire rst, output reg out_a);\n"
        "  always @(posedge clk) out_a <= rst ? 1'b0 : ~out_a;\n"
        "endmodule\n",
        encoding="ascii",
    )
    (root / "tb" / "tb_top.v").write_text("module tb_top; endmodule\n", encoding="ascii")
    (root / "extra.txt").write_text("x\n", encoding="ascii")
    (root / "data.txt").write_text("d\n", encoding="ascii")
    chip = root / "chip.toml"
    pads = root / "pads.toml"
    chip.write_text(_dump_toml(_BASE_CHIP), encoding="utf-8")
    pads.write_text(_dump_toml(_BASE_PADS), encoding="utf-8")
    return chip, pads


def _all_paths(obj, prefix=()):
    paths = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            p = (*prefix, k)
            paths.append(p)
            paths.extend(_all_paths(v, p))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            p = (*prefix, i)
            paths.append(p)
            paths.extend(_all_paths(v, p))
    return paths


def _delete_path(obj, path):
    cur = obj
    for step in path[:-1]:
        cur = cur[step]
    last = path[-1]
    if isinstance(cur, dict) and last in cur:
        del cur[last]
    elif isinstance(cur, list) and isinstance(last, int) and last < len(cur):
        del cur[last]


def _set_path(obj, path, value):
    cur = obj
    for step in path[:-1]:
        cur = cur[step]
    cur[path[-1]] = value


def _duplicate_path(obj, path):
    cur = obj
    for step in path[:-1]:
        cur = cur[step]
    last = path[-1]
    if isinstance(cur, list) and isinstance(last, int) and last < len(cur):
        cur.append(copy.deepcopy(cur[last]))
    elif isinstance(cur, dict) and isinstance(cur.get(last), list) and cur[last]:
        cur[last].append(copy.deepcopy(cur[last][0]))


def _try_load(loader, expected_cls, path: Path) -> str | None:
    try:
        result = loader(path)
    except ConfigError:
        return None
    except BaseException as exc:
        return f"{type(exc).__name__}: {exc}"
    if not isinstance(result, expected_cls):
        return f"returned {type(result).__name__}, expected {expected_cls.__name__}"
    return None


class ConfigRobustnessTests(unittest.TestCase):
    def test_base_synthetic_project_loads(self):
        with tempfile.TemporaryDirectory() as tmp:
            chip, pads = _make_project(Path(tmp).resolve())
            self.assertIsInstance(load_project(chip), ProjectConfig)
            self.assertIsInstance(load_pad_map(pads), PadConfig)

    def test_chip_toml_deterministic_mutations(self):
        rng = random.Random(SEED)
        escapes: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            chip, _ = _make_project(Path(tmp).resolve())
            paths = _all_paths(_BASE_CHIP)

            for p in paths:
                doc = copy.deepcopy(_BASE_CHIP)
                _delete_path(doc, p)
                chip.write_text(_dump_toml(doc), encoding="utf-8")
                err = _try_load(load_project, ProjectConfig, chip)
                if err:
                    escapes.append(f"chip drop {p}: {err}")

            for p in paths:
                doc = copy.deepcopy(_BASE_CHIP)
                _duplicate_path(doc, p)
                chip.write_text(_dump_toml(doc), encoding="utf-8")
                err = _try_load(load_project, ProjectConfig, chip)
                if err:
                    escapes.append(f"chip dup {p}: {err}")

            for i in range(250):
                doc = copy.deepcopy(_BASE_CHIP)
                chosen = []
                for _ in range(rng.randint(1, 3)):
                    kind = rng.choice(("drop", "replace", "dup"))
                    p = rng.choice(paths)
                    if kind == "drop":
                        try:
                            _delete_path(doc, p)
                            chosen.append(("drop", p))
                        except (KeyError, IndexError, TypeError):
                            pass
                    elif kind == "dup":
                        try:
                            _duplicate_path(doc, p)
                            chosen.append(("dup", p))
                        except (KeyError, IndexError, TypeError):
                            pass
                    else:
                        val = rng.choice(_COMMON_BAD_VALUES)
                        try:
                            _set_path(doc, p, val)
                            chosen.append(("replace", p, repr(val)))
                        except (KeyError, IndexError, TypeError):
                            pass
                chip.write_text(_dump_toml(doc), encoding="utf-8")
                err = _try_load(load_project, ProjectConfig, chip)
                if err:
                    escapes.append(f"chip fuzz[{i}] {chosen}: {err}")

            raw_cases = [
                ("raw-nul", b"schema_version = 1\x00"),
                ("dup-key", b"schema_version = 1\nschema_version = 1\n"),
                ("huge-int", b"schema_version = " + b"9" * 500 + b"\n"),
                ("nan-period", _dump_toml(_BASE_CHIP).replace("period_ns = 100.0", "period_ns = nan").encode("utf-8")),
                ("inf-period", _dump_toml(_BASE_CHIP).replace("period_ns = 100.0", "period_ns = inf").encode("utf-8")),
                ("ninf-period", _dump_toml(_BASE_CHIP).replace("period_ns = 100.0", "period_ns = -inf").encode("utf-8")),
                ("ctrl-in-key", b'"a\x00b" = 1\n'),
                ("ctrl-in-raw", _dump_toml(_BASE_CHIP).replace('"demo"', '"de\x07mo"').encode("utf-8")),
                ("date-value", b"schema_version = 2026-12-28\n"),
            ]
            for label, payload in raw_cases:
                chip.write_bytes(payload)
                err = _try_load(load_project, ProjectConfig, chip)
                if err:
                    escapes.append(f"chip raw {label}: {err}")

        self.assertEqual(escapes, [], "\n".join(escapes))

    def test_pads_toml_deterministic_mutations(self):
        rng = random.Random(SEED + 1)
        escapes: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            _, pads = _make_project(Path(tmp).resolve())
            paths = _all_paths(_BASE_PADS)

            for p in paths:
                doc = copy.deepcopy(_BASE_PADS)
                _delete_path(doc, p)
                pads.write_text(_dump_toml(doc), encoding="utf-8")
                err = _try_load(load_pad_map, PadConfig, pads)
                if err:
                    escapes.append(f"pads drop {p}: {err}")

            for p in paths:
                doc = copy.deepcopy(_BASE_PADS)
                _duplicate_path(doc, p)
                pads.write_text(_dump_toml(doc), encoding="utf-8")
                err = _try_load(load_pad_map, PadConfig, pads)
                if err:
                    escapes.append(f"pads dup {p}: {err}")

            for i in range(250):
                doc = copy.deepcopy(_BASE_PADS)
                chosen = []
                for _ in range(rng.randint(1, 3)):
                    kind = rng.choice(("drop", "replace", "dup"))
                    p = rng.choice(paths)
                    if kind == "drop":
                        try:
                            _delete_path(doc, p)
                            chosen.append(("drop", p))
                        except (KeyError, IndexError, TypeError):
                            pass
                    elif kind == "dup":
                        try:
                            _duplicate_path(doc, p)
                            chosen.append(("dup", p))
                        except (KeyError, IndexError, TypeError):
                            pass
                    else:
                        val = rng.choice(_PADS_BAD_VALUES)
                        try:
                            _set_path(doc, p, val)
                            chosen.append(("replace", p, repr(val)))
                        except (KeyError, IndexError, TypeError):
                            pass
                pads.write_text(_dump_toml(doc), encoding="utf-8")
                err = _try_load(load_pad_map, PadConfig, pads)
                if err:
                    escapes.append(f"pads fuzz[{i}] {chosen}: {err}")

            raw_cases = [
                ("invalid-utf8", b"\xff\xfe\x00\x01"),
                ("raw-nul", b"schema_version = 1\x00"),
                ("dup-key", b"schema_version = 1\nschema_version = 1\n"),
                ("huge-slot", b'schema_version = 1\nframe = "scl-c1d-2mm"\nprofile_version = "0.1.0"\n[[slot]]\nslot = ' + b"9" * 500 + b'\nunused = "x"\n'),
                ("ctrl-unused", b'schema_version = 1\nframe = "scl-c1d-2mm"\nprofile_version = "0.1.0"\n[[slot]]\nslot = 1\nunused = "a\\u0000b"\n'),
                ("nan-slot", b'schema_version = 1\nframe = "scl-c1d-2mm"\nprofile_version = "0.1.0"\n[[slot]]\nslot = nan\nunused = "x"\n'),
                ("nonstring-frame", b'schema_version = 1\nframe = 123\nprofile_version = 456\n'),
                ("bool-ver", b'schema_version = true\nframe = "scl-c1d-2mm"\nprofile_version = "0.1.0"\n'),
            ]
            for label, payload in raw_cases:
                pads.write_bytes(payload)
                err = _try_load(load_pad_map, PadConfig, pads)
                if err:
                    escapes.append(f"pads raw {label}: {err}")

        self.assertEqual(escapes, [], "\n".join(escapes))

    def test_pads_loader_rejects_bad_types_and_control_chars(self):
        cases = {
            "bool-schema": b'schema_version = true\nframe = "scl-c1d-2mm"\nprofile_version = "0.1.0"\n',
            "int-frame": b'schema_version = 1\nframe = 123\nprofile_version = "0.1.0"\n',
            "int-profile": b'schema_version = 1\nframe = "scl-c1d-2mm"\nprofile_version = 456\n',
            "list-unused": b'schema_version = 1\nframe = "scl-c1d-2mm"\nprofile_version = "0.1.0"\n[[slot]]\nslot = 1\nunused = ["bad"]\n',
            "blank-unused": b'schema_version = 1\nframe = "scl-c1d-2mm"\nprofile_version = "0.1.0"\n[[slot]]\nslot = 1\nunused = "   "\n',
            "nul-unused": b'schema_version = 1\nframe = "scl-c1d-2mm"\nprofile_version = "0.1.0"\n[[slot]]\nslot = 1\nunused = "a\\u0000b"\n',
            "ctrl-port": b'schema_version = 1\nframe = "scl-c1d-2mm"\nprofile_version = "0.1.0"\n[[slot]]\nslot = 1\nport = "a\\u0007b"\npad_cell = "OPAD04"\ndriver = "INVR04"\n',
            "invalid-utf8": b"\xff\xfe\x00\x01",
        }
        with tempfile.TemporaryDirectory() as tmp:
            pads = Path(tmp).resolve() / "pads.toml"
            for label, payload in cases.items():
                with self.subTest(case=label):
                    pads.write_bytes(payload)
                    with self.assertRaises(PadError):
                        load_pad_map(pads)

    def test_validate_pads_out_of_range_unused_slot_fails_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            pads = Path(tmp).resolve() / "pads.toml"
            profile = load_profile()
            for bad_slot in (-1, 99):
                with self.subTest(slot=bad_slot):
                    pads.write_text(
                        f'schema_version = 1\nframe = "scl-c1d-2mm"\nprofile_version = "0.1.0"\n'
                        f'[[slot]]\nslot = {bad_slot}\nunused = "shipped-input-pad-open"\n',
                        encoding="utf-8",
                    )
                    pc = load_pad_map(pads)
                    rows = {r.id: r for r in validate_pads(pc, profile)}
                    self.assertEqual(rows["pads.slot_coverage"].status, CheckStatus.FAIL)
                    self.assertEqual(rows["pads.unused"].status, CheckStatus.FAIL)
                    self.assertIn(str(bad_slot), rows["pads.unused"].message)

    def test_chip_toml_invalid_utf8_raises_config_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            chip = Path(tmp).resolve() / "chip.toml"
            chip.write_bytes(b"\xff\xfe\x00\x01")
            with self.assertRaises(ConfigError) as ctx:
                load_project(chip)
            self.assertIn(str(chip), str(ctx.exception))

    def test_chip_toml_huge_int_number_raises_config_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            chip, _ = _make_project(Path(tmp).resolve())
            text = _dump_toml(_BASE_CHIP).replace("period_ns = 100.0", "period_ns = " + "9" * 400)
            chip.write_text(text, encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_project(chip)

    def test_chip_toml_wrong_schema_version_names_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            chip = Path(tmp).resolve() / "chip.toml"
            chip.write_text("schema_version = 99\n", encoding="utf-8")
            with self.assertRaises(ConfigError) as ctx:
                load_project(chip)
            self.assertIn(str(chip), str(ctx.exception))
            self.assertIn("schema_version", str(ctx.exception))

    def test_toolchain_invalid_utf8_and_schema_version_name_file(self):
        from chipauto.toolchain import ToolchainError, load_toolchain

        with tempfile.TemporaryDirectory() as tmp:
            tc = Path(tmp).resolve() / "toolchain.toml"
            tc.write_bytes(b"\xff\xfe\x00\x01")
            with self.assertRaises(ToolchainError) as ctx:
                load_toolchain(tc)
            self.assertIn(str(tc), str(ctx.exception))

            tc.write_text("schema_version = 99\n", encoding="utf-8")
            with self.assertRaises(ToolchainError) as ctx:
                load_toolchain(tc)
            self.assertIn(str(tc), str(ctx.exception))
            self.assertIn("schema_version", str(ctx.exception))

    def test_validate_missing_toolchain_names_project_file(self):
        import io
        from contextlib import redirect_stderr, redirect_stdout
        from chipauto import cli

        with tempfile.TemporaryDirectory() as tmp:
            chip, _ = _make_project(Path(tmp).resolve())
            err = io.StringIO()
            with redirect_stdout(io.StringIO()), redirect_stderr(err):
                code = cli.main(["validate", str(chip)])
            self.assertEqual(code, 2)
            self.assertIn(str(chip), err.getvalue())


if __name__ == "__main__":
    unittest.main()
