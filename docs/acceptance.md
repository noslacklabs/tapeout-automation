# Acceptance projects

Two public designs on three open processes, plus planted defects that each must be caught by the check named for it.
`scripts/acceptance.py` runs them and checks the outcome; CI runs it on every push, one job per process.

| Design | IHP SG13G2 | sky130A | gf180mcuD |
|---|---|---|---|
| 8-bit counter, one file | [counter-ihp](../projects/counter-ihp) | [counter-sky130](../projects/counter-sky130) | [counter-gf180](../projects/counter-gf180) |
| 4-bit PWM, three files (prescaler, core, top) | [pwm-ihp](../projects/pwm-ihp) | [pwm-sky130](../projects/pwm-sky130) | [pwm-gf180](../projects/pwm-gf180) |

Each design has the same RTL, testbench, 50 MHz clock and die size on every process (a test checks that the files are
identical). Only the PDK, cell library and output loads differ.

The PWM testbench counts how many clocks the output is high in one full period for duty 0, 1, 5 and 15 and expects
twice the duty value out of 32. It runs on the RTL and on the routed netlist, without delays and with each SDF corner.

## Larger examples

Two more open designs with self-checking testbenches. Each has one project file per open process:
`chip-ihp-sg13g2.toml`, `chip-sky130A.toml` and `chip-gf180mcuD.toml`.

- [uart-fifo](../projects/uart-fifo): a UART with 8-byte transmit and receive FIFOs, four files.
- [spi-regs](../projects/spi-regs): an SPI peripheral with eight registers, PWM and GPIO.

Results on 30 December 2026: all six build with exit 0 and 24 of 24 required checks.

| Project | Process | Die | Worst setup slack | Worst hold slack | Density limits missed, no fill |
|---|---|---:|---:|---:|---:|
| uart-fifo | IHP SG13G2 | 210 × 210 µm | 12.646 ns | 0.113 ns | 12 of 16 |
| uart-fifo | sky130A | 170 × 170 µm | 9.457 ns | 0.107 ns | 12 of 14 |
| uart-fifo | gf180mcuD | 280 × 280 µm | 3.302 ns | 0.284 ns | 4 of 6 |
| spi-regs | IHP SG13G2 | 175 × 175 µm | 12.867 ns | 0.119 ns | 12 of 16 |
| spi-regs | sky130A | 130 × 130 µm | 11.123 ns | 0.104 ns | 12 of 14 |
| spi-regs | gf180mcuD | 210 × 210 µm | 4.733 ns | 0.239 ns | 5 of 6 |

The last column is the [density check](signoff-checks.md#layer-density-30-dec-2026), which warns until fill metal is added.

```bash
chipauto build projects/uart-fifo/chip-ihp-sg13g2.toml
chipauto build projects/spi-regs/chip-ihp-sg13g2.toml
```

- `uart-fifo` on sky130 and gf180 and `spi-regs` on sky130 set `SYNTH_ABC_BUFFERING = true`. Without it one weak driver
  goes over the cell library's slew and capacitance limits, and `timing_limits` fails.
- `tools/chipauto/tests/test_examples.py` plants 34 bugs in the RTL, one at a time, and requires the testbenches to
  catch every one. It runs wherever Icarus Verilog is found.
- `spi-regs` sets `CTS_CLK_MAX_WIRE_LENGTH = 40` on IHP. Without it one clock buffer drives 16 loads against a limit
  of 8, and `timing_limits` fails.
- `scripts/acceptance.py` does not build these two, so CI covers their RTL and not their layout.

## Planted defects

| Defect | How it is made | Must give | Caught by |
|---|---|---|---|
| PWM duty one tick too long | `(phase < duty)` changed to `(phase <= duty)` in a copy of the PWM | exit 1 | `rtl_tests`, `routed_tests` (every case FAIL) |
| Clock the design cannot meet | the counter at 0.8 ns | exit 1 | `timing_setup`; on IHP also `timing_hold` |
| Metal strip too narrow | a 0.05 µm strip drawn into the finished counter layout | `drc` FAIL | KLayout and Magic, each on its own |
| Flip-flop pins swapped | two pins of one flip-flop exchanged in the netlist extracted from the layout | `lvs` FAIL | Netgen |

The script fails if any build gives another exit code or another set of failed required checks. The two layout defects
(`scripts/layout_defects.py`) rerun LibreLane's own DRC and LVS steps on a passing counter. A control case without a
defect must pass, so a step that always fails cannot count as catching one.

## Running it

```bash
. ~/.local/share/chipauto/env.sh
python3 scripts/acceptance.py --pdk ihp-sg13g2 --out acceptance
```

It writes one HTML report per build and `summary.md` to the output directory. Without `--pdk` it runs all three processes, which
must then all be in the toolchain file ([installing](install.md#more-than-one-process)). It takes about four minutes
per process.

## Results (29 December 2026)

Every case came out as expected on all three processes: 6 clean builds with exit 0 and 24 of 24 required checks, 6
defect builds with exit 1, and 9 layout cases (3 controls, 6 defects).

| Project | Cells (no fill) | Worst setup slack | Worst hold slack | First output after the clock, min / typ / max SDF |
|---|---:|---:|---:|---:|
| counter-ihp | 73 | 10.378 ns | 0.224 ns | 243 / 363 / 573 ps |
| counter-sky130 | 198 | 8.184 ns | 0.121 ns | 639 / 969 / 1815 ps |
| counter-gf180 | 149 | 3.181 ns | 0.352 ns | 1654 / 2663 / 4925 ps |
| pwm-ihp | 68 | 14.104 ns | 0.156 ns | 234 / 344 / 544 ps |
| pwm-sky130 | 138 | 13.592 ns | 0.116 ns | 617 / 931 / 1750 ps |
| pwm-gf180 | 118 | 10.668 ns | 0.226 ns | 1594 / 2572 / 4761 ps |

Slacks are the worst over every signoff corner at the 20 ns clock. ChipAuto's STA agrees with LibreLane's within 10 ps in
all of them. The cell counts for sky130 and gf180 include the tap cells those libraries need.
