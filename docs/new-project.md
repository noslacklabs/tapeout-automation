# Starting a project and reading results

## `chipauto init`

```bash
chipauto init my-chip --target librelane                      # starter design that builds as is
chipauto init pwm --target librelane --rtl pwm.v --top pwm    # your RTL
chipauto init blinky --target librelane --pdk sky130A         # another process
```

- **Starter design:** a 4-bit counter with enable and a wrap flag, a self-checking testbench and a complete
  `chip.toml`.
- **Process:** `--pdk` is `ihp-sg13g2`, `sky130A` or `gf180mcuD`. The default is `CHIPAUTO_PDK`, which the container image and
  `env.sh` set to the process they were installed with, else `ihp-sg13g2`.
- **Your RTL:** Yosys reads the top module's ports. The clock and reset are found by common names
  (`clk`, `clock`, `rst_n`, `reset`, ...) or given with `--clock`, `--reset` and `--reset-active`. Every other
  port gets I/O constraints (5% to 20% of the clock period, and the PDK's usual load: 6 fF on IHP, 34 fF on sky130, 73 fF on gf180). The RTL is
  copied into `rtl/`. A starter testbench checks only that every output is known after reset.
- **Nothing is hidden:** every guess and placeholder is written to `verification.manual_items`, so it shows in
  every build report until someone reviews it. Bidirectional ports are refused.
- Yosys comes from `--yosys`, then `PATH`, then the LibreLane toolchain in `CHIPAUTO_TOOLCHAIN`.

## `chipauto report`

```bash
chipauto report pwm                                   # newest run of the project, in the terminal
chipauto report pwm --format html --out report.html   # one self-contained HTML file
chipauto report pwm --format markdown                 # for a pull request or CI summary
chipauto report path/to/run --verify --exit-code      # recheck every hash; exit with the run's code
```

The report opens with the verdict (PASS, FAIL or INCOMPLETE with the exit code) and the required-check
counts, then lists what needs attention first: failed and not-run required checks with the evidence file to
open, and any WARN. It then gives size (cells without fill, die area, utilization, power where the flow reports
them), timing per corner (setup and hold slack, violations, and an Fmax estimate from period minus worst setup
slack), every check by stage, signoff blockers, manual items, final artifacts with SHA-256 and tool versions.
It reads only what the run recorded, and never changes the run. `--verify` exits 2 if any
artifact or evidence file changed since the run.

The Fmax estimate is first order: the I/O constraints are part of the timing, so a run whose I/O delays scale
with the period gives a different figure from a register-to-register limit.

## Results (19 Dec 2026, cloud Linux, the Part 5 toolchain)

- `chipauto init blinky --target librelane`, then `chipauto build`: exit 0 in 78 s, all 24 required checks PASS.
- An 8-bit PWM imported with `--rtl`: exit 0 in 72 s, 107 cells, 154 MHz estimate at the slow corner.
  The same PWM at a 1 ns clock: exit 1, `timing_setup` and `timing_hold` FAIL; the report lists both first.
