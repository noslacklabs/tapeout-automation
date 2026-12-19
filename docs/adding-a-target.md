# Adding a target

A target is a PDK plus the flow that implements it. The engine owns the run directory, the snapshot of inputs,
the result contract and the exit policy; a target owns its project schema, its toolchain file, its stages and the
minimum set of checks a full build must pass. The LibreLane target (`tools/chipflow/chipflow/targets/librelane/`)
is the worked example below: about 1,200 lines, of which most are checks.

## The rules a target must keep

These are what make a chipflow verdict trustworthy. Every target is held to them.

1. **No verdict from an exit code.** A tool finishing is not a PASS. Read its reports and decide.
2. **PASS and FAIL need evidence.** A `CheckResult` with PASS or FAIL carries the evidence files (run-relative,
   with SHA-256) and the input hashes it judged. `chipflow.signoff.evidence.Evidence` builds both.
3. **Missing is NOT RUN, never PASS.** A missing, empty, truncated or inconsistent report gives `NOT RUN`, which
   makes the build exit 2. A complete report that shows a defect gives `FAIL` (exit 1).
4. **Required means required.** Declare a minimum check list; the engine adds every project-declared check to it
   and a build cannot reach exit 0 while any of them is missing.
5. **The flow's own checkers do not decide.** If the flow can stop on its own DRC or timing checker, let it
   finish and judge the reports yourself, as the LibreLane target does.
6. **Nothing from the caller's environment.** Tools come only from the toolchain file's search path, and
   `chipflow doctor` fingerprints each one (path, SHA-256, version) along with the PDK.

## Files to add

| File | What it does | LibreLane example |
|---|---|---|
| `targets/<id>/project.py` | Strict loader for `chip.toml` with `technology.id = "<id>"`: unknown keys are errors, paths stay inside the project, every number is range-checked. Expose `dependencies` (every input file, for the snapshot) and `build_root` | `load_project`, `LibreLaneProject`, `ProjectError` |
| `targets/<id>/toolchain.py` | Loader for the toolchain TOML (`kind = "<id>"`) and `fingerprint()`, which checks every tool's version and hash and the PDK commit | `load_toolchain`, `fingerprint`, `FLOW_TOOLS` |
| `targets/<id>/checks.py` | `REQUIRED_CHECKS`, `REQUIRED_ARTIFACTS`, `SIGNOFF_BLOCKERS` and one function per check that reads a report and returns a `CheckResult` | `check_drc`, `check_lvs`, `check_flow_constraints`, `assess` |
| `targets/<id>/build.py` | `build(project, toolchain, argv, preflight_only)` and `doctor(toolchain, pdk)`: create the run, snapshot inputs, run the stages, write `result.json` with `BuildResult`, return its exit code | `build`, `doctor` |

## Reuse the shared signoff

Most targets only need to hand files to `chipflow.signoff`, which every target shares:

| Module | Give it | You get |
|---|---|---|
| `signoff.spef.check_spef` | SPEF files, the top name, the routed net names from your DEF | `parasitic_artifact`, `parasitic_units`, `parasitic_coverage` |
| `signoff.sta.run_sta` + `assess_sta` | OpenSTA, the routed netlist, the SDC, Liberty files and SPEF per corner (`StaCorner(name, kind, liberty, spef)`, kind `min`/`typ`/`max`) | `timing_coverage`, `timing_setup`, `timing_hold`, `timing_limits`, `sdf_min`/`typ`/`max`, plus `summary.txt` per corner that `chipflow report` reads |
| `signoff.sim.run_case`, `assess_tests`, `assess_probe` | Icarus, the testbenches, the routed netlist with the PDK's cell models, the SDFs | `rtl_tests`, `routed_tests`, `sdf_annotation_probe` |

Corner names, Liberty paths and the cell-model file are the only PDK facts these need. The LibreLane target keeps
them in `STA_CORNERS` (`project.py`) and reads the cell models from `<pdk>/libs.ref/<scl>/verilog/`.

## Wire it in

1. Add the id to `TARGETS` in `targets/__init__.py`. `project_target()` and `toolchain_target()` then accept it.
2. In `cli.py`, route `doctor`, `validate` and `build` to your module the way `_librelane_command` does for
   `librelane`: check `project_target(args.project)` (or `toolchain_target(args.toolchain)` for `doctor`), call
   your `build`/`doctor`, and turn your loader errors into exit 2.
3. Optional: teach `chipflow init` your project format in `scaffold.py` (add the id to the `--target` choices and a
   writer like `librelane_toml`). `chipflow report` needs nothing: it reads `result.json`, any
   `stages/**/summary.txt` the shared STA wrote, and the toolchain fingerprint.
4. Optional: an installer pin in `install.py` (`PDKS`) if the PDK is open.

## Test it

Copy the pattern in `tests/test_librelane_target.py`: a `Fixture` writes small shell scripts that stand in for the
flow and its tools and produce reports, with a `mode` switch for each defect. Cover at least:

- a clean run exits 0 with every required check PASS;
- each design defect (DRC marker, LVS mismatch, negative slack, an unconstrained port) exits 1 with that check FAIL;
- each broken report (missing, empty, truncated, wrong top cell, count mismatch, tool crash) exits 2 with NOT RUN;
- the minimum check list has no duplicates and the project cannot remove a required check.

Then run one real build of a public design and record its numbers in `docs/<id>-target.md`, as
[LibreLane target](librelane-target.md) does. If the flow runs in CI, add a job like the counter job in
`.github/workflows/ci.yml`.

## Checklist

- [ ] loader rejects unknown keys and paths outside the project
- [ ] toolchain file names every tool; `doctor` fingerprints them and the PDK
- [ ] every required check has a positive test, a FAIL test and a NOT RUN test
- [ ] no check passes on a missing file or a tool's exit code alone
- [ ] `SIGNOFF_BLOCKERS` lists what still stands between a build and a tapeout
- [ ] a real public build exits 0, and a deliberate defect exits 1
