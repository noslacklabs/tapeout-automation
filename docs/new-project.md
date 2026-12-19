# Starting a project and reading results

## `chipflow init`

```bash
chipflow init my-chip --target librelane                      # starter design that builds as is
chipflow init pwm --target librelane --rtl pwm.v --top pwm    # your RTL
chipflow init pwm-scl --target scl_c1d --rtl pwm.v --top pwm  # your RTL on the SCL 2x2 mm frame
```

- **Starter design:** a 4-bit counter with enable and a wrap flag, a self-checking testbench and a complete
  `chip.toml` (plus `pads.toml` for SCL). It is small enough for the SCL frame's 12 signal pads.
- **Your RTL:** Yosys reads the top module's ports. The clock and reset are found by common names
  (`clk`, `clock`, `rst_n`, `reset`, ...) or given with `--clock`, `--reset` and `--reset-active`. Every other
  port gets I/O constraints (5% to 20% of the clock period, 6 fF loads on LibreLane, 30 pF on SCL). The RTL is
  copied into `rtl/`. A starter testbench checks only that every output is known after reset.
- **SCL pads:** ports are placed on the profile's qualified slots: the clock on `IPAD30`, the reset on `IPAD3D`,
  other inputs on `IPAD2D`, outputs on `OPAD04` with its `INVR04` driver; free slots keep the frame's shipped
  input pad. A design with more than 6 input or 6 output bits is refused with that limit named.
- **Nothing is hidden:** every guess and placeholder is written to `verification.manual_items`, so it shows in
  every build report until someone reviews it. Bidirectional ports are refused on both targets.
- Yosys comes from `--yosys`, then `PATH`, then the LibreLane toolchain in `CHIPFLOW_TOOLCHAIN`.

## `chipflow report`

```bash
chipflow report pwm                                   # newest run of the project, in the terminal
chipflow report pwm --format html --out report.html   # one self-contained HTML file
chipflow report pwm --format markdown                 # for a pull request or CI summary
chipflow report path/to/run --verify --exit-code      # recheck every hash; exit with the run's code
```

The report opens with the verdict (PASS, FAIL or INCOMPLETE with the exit code) and the required-check
counts, then lists what needs attention first: failed and not-run required checks with the evidence file to
open, and any WARN. It then gives size (cells without fill, die area, utilization, power where the flow reports
them), timing per corner (setup and hold slack, violations, and an Fmax estimate from period minus worst setup
slack), every check by stage, signoff blockers, manual items, final artifacts with SHA-256 and tool versions.
It reads only what the run recorded, works for both targets and never changes the run. `--verify` exits 2 if any
artifact or evidence file changed since the run.

The Fmax estimate is first order: the I/O constraints are part of the timing, so a run whose I/O delays scale
with the period gives a different figure from a register-to-register limit.

## Results (19 Dec 2026, cloud Linux, the Part 5 toolchain)

- `chipflow init blinky --target librelane`, then `chipflow build`: exit 0 in 78 s, all 24 required checks PASS.
- An 8-bit PWM imported with `--rtl`: exit 0 in 72 s, 107 cells, 154 MHz estimate at the slow corner.
  The same PWM at a 1 ns clock: exit 1, `timing_setup` and `timing_hold` FAIL; the report lists both first.
- A 4-bit PWM and the starter design initialised for `scl_c1d`: the project loads and all pad checks PASS
  against the elaborated design. An SCL build still needs the confidential kit and was not run here.
