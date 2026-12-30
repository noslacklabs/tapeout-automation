# Quickstart

From an empty folder to a checked chip layout in about ten minutes, then on to your own design. You need an x86-64
Linux machine (WSL2 on Windows works) with Docker or Podman, or with Nix.

## 1. Get ChipAuto

Pick a process. Each has its own image with the tools, LibreLane and that PDK inside, and nothing else to download:

| Process | Image tag | Name in `chip.toml` |
|---|---|---|
| IHP SG13G2, 130 nm | `ihp-sg13g2` | `ihp-sg13g2` |
| SkyWater SKY130, 130 nm | `sky130a` | `sky130A` |
| GlobalFoundries GF180MCU, 180 nm | `gf180mcud` | `gf180mcuD` |

Make an empty folder and open a shell in the image. The folder appears as `/work`, and your files keep your owner:

```bash
mkdir chips && cd chips
docker run --rm -it --user "$(id -u):$(id -g)" -v "$PWD:/work" ghcr.io/noslacklabs/chipauto:ihp-sg13g2 bash
```

> **The images are not published yet.** Until they are, build the one you want first; it takes about ten minutes
> and gives it the same name:
>
> ```bash
> git clone https://github.com/noslacklabs/tapeout-automation
> docker build -f tapeout-automation/docker/Dockerfile --build-arg PDK=ihp-sg13g2 -t ghcr.io/noslacklabs/chipauto:ihp-sg13g2 tapeout-automation
> ```

With Podman, write `podman` for `docker` and leave out `--user ...`. Without containers, use Nix:
[installing](install.md#linux-with-nix).

## 2. Build a first chip

In that shell:

```bash
chipauto init first-chip --target librelane
chipauto build first-chip/chip.toml
chipauto report first-chip
```

`init` writes a 4-bit counter with its testbench and constraints, for the image's process. The build takes one to two
minutes and ends with `Exit 0`. The report opens with `first-chip: PASS (exit 0)` and 24 required checks passing.

The run is in `first-chip/builds/run-*/`: `result.json`, every stage's evidence, and `artifacts/` with the GDS, DEF,
netlists, SPEF and SDFs. For a report you can open in a browser:

```bash
chipauto report first-chip --format html --out first-chip/report.html
```

## 3. Start your own project

Put your Verilog in the folder, then:

```bash
chipauto init my-chip --target librelane --rtl top.v --top top
```

Yosys reads the top module's ports. The clock and reset are found by name (`clk`, `rst_n`, ...); pass `--clock`,
`--reset` and `--reset-active` if the names differ.

Then open `my-chip/chip.toml` and review what `init` could only guess. Each guess is listed under
`verification.manual_items`, and the report repeats them until you remove them:

| Field | What to set |
|---|---|
| `clock.period_ns` | your target clock period (default 20 ns) |
| `reset.kind`, `reset.active` | as the RTL actually behaves |
| `io.inputs`, `io.outputs` | real input/output delays and output loads (the defaults are 5% to 20% of the period and the PDK's usual load) |
| `floorplan` | `core_utilization_pct = 40.0` lets LibreLane size the die; use `die_um = [w, h]` for a fixed size |
| `tb/<top>_tb.v` | the starter testbench only checks that outputs leave X after reset; add real checks, each printing one `PASS:` or `FAIL:` line, and set `expected_passes` |

## 4. Build and read the result

```bash
chipauto build my-chip/chip.toml
chipauto report my-chip
```

| Exit | What to do |
|---|---|
| 0 | every required check passed |
| 1 | the report's "Needs attention" list names the failed checks and the evidence file to open first (for example `timing_setup` with the slack per corner) |
| 2 | something did not run; the same list says which check and why (a missing tool, a crashed step, a testbench that printed the wrong number of lines) |

For CI, `chipauto report my-chip --exit-code` exits with the run's own code, and `--verify` rechecks every
artifact hash.

## Next

- [Reference projects](acceptance.md): a counter and a PWM on all three processes, and the defects they must catch.
- [New projects and reports](new-project.md): everything `init` and `report` do.
- [LibreLane target](librelane-target.md) and [signoff checks](signoff-checks.md): what each check means.
- [Adding a target](adding-a-target.md): bring another PDK or flow.
