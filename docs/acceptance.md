# Acceptance projects

Four public projects, two designs on two targets, plus planted defects that each must be caught by the check named
for it. `scripts/acceptance.py` runs the builds and checks the exit codes; CI runs it on every push.

| Project | Target | Design | Status |
|---|---|---|---|
| [counter-ihp](../projects/counter-ihp) | LibreLane, IHP SG13G2 | 8-bit counter, one file | exit 0, 24 required checks |
| [pwm-ihp](../projects/pwm-ihp) | LibreLane, IHP SG13G2 | 4-bit PWM, three files (prescaler, core, top) | exit 0, 24 required checks |
| [counter-scl](../projects/counter-scl) | SCL C1D 1.2 µm | 4-bit counter written by `chipflow init` | pads match the elaborated design; RTL test passes; physical build needs the kit |
| [pwm-scl](../projects/pwm-scl) | SCL C1D 1.2 µm | the same three PWM files as pwm-ihp (a test checks they are identical) | pads match the elaborated design; RTL test passes; physical build needs the kit |

The PWM testbench counts how many clocks the output is high in one full period for duty 0, 1, 5 and 15 and expects
twice the duty value out of 32. It runs on the RTL and, on the IHP target, on the routed netlist without delays and
with each SDF corner.

## Larger examples

Two more open designs with self-checking testbenches. Each has one project file per open process:
`chip-ihp-sg13g2.toml`, `chip-sky130A.toml` and `chip-gf180mcuD.toml`.

| Project | Design | IHP SG13G2 (30 Dec 2026, cloud Linux) |
|---|---|---|
| [uart-fifo](../projects/uart-fifo) | UART with 8-byte transmit and receive FIFOs, four files | exit 0, 24 required checks; 210 × 210 µm die, worst setup slack 12.6 ns, worst hold slack 0.11 ns |
| [spi-regs](../projects/spi-regs) | SPI peripheral with eight registers, PWM and GPIO | exit 0, 24 required checks; 175 × 175 µm die, worst setup slack 12.9 ns, worst hold slack 0.12 ns |

```bash
chipflow build projects/uart-fifo/chip-ihp-sg13g2.toml
chipflow build projects/spi-regs/chip-ihp-sg13g2.toml
```

- The sky130 and gf180 files have **not been through layout yet**: their RTL tests pass, and so does the netlist
  mapped to each process's cells, but the die sizes are estimates.
- `tools/chipflow/tests/test_examples.py` plants 34 bugs in the RTL, one at a time, and requires the testbenches to
  catch every one. It runs wherever Icarus Verilog is found.
- `spi-regs` sets `CTS_CLK_MAX_WIRE_LENGTH = 40` on IHP. Without it one clock buffer drives 16 loads against a limit
  of 8, and `timing_limits` fails.
- `scripts/acceptance.py` does not build these two, so CI covers their RTL and not their layout.

## Planted defects

| Defect | How it is made | Must give | Caught by |
|---|---|---|---|
| PWM duty one tick too long | `(phase < duty)` changed to `(phase <= duty)` in a copy of pwm-ihp | exit 1 | `rtl_tests`, `routed_tests` (every case FAIL) |
| Clock the design cannot meet | counter-ihp at 0.8 ns | exit 1 | `timing_setup`, `timing_hold` |

The script fails if any case gives another exit code or another set of failed required checks.

## Running it

```bash
. ~/.local/share/chipflow/env.sh
python3 scripts/acceptance.py --out acceptance
python3 scripts/acceptance.py --out acceptance --scl-toolchain toolchains/local.wsl.toml
```

It writes one HTML report per case and `summary.md` to the output directory. With `--scl-toolchain` it also builds
counter-scl and pwm-scl and expects exit 1 with `parasitic_validation` as the only failed check: the SCL profile
records raw OpenRCX extraction as unvalidated (`SCL-C1D-RCX-001`), so no SCL build can reach exit 0 yet. That is the
expectation to confirm on the kit; it has not been run.

## Results (19 December 2026, cloud Linux, the Part 5 toolchain)

| Case | Expected exit | Exit | Failed required checks |
|---|---:|---:|---|
| counter-ihp | 0 | 0 | none |
| pwm-ihp | 0 | 0 | none |
| defect: PWM duty off by one tick | 1 | 1 | routed_tests, rtl_tests |
| defect: counter at 0.8 ns | 1 | 1 | timing_hold, timing_setup |

pwm-ihp: 68 cells (no fill), 100 × 100 µm die, setup slack 14.1 ns at the slow corner (about 170 MHz estimate),
hold slack 0.16 ns at the fast corner, SDF probe 234 / 344 / 544 ps.
