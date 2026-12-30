# Continuous integration

`.github/workflows/ci.yml` runs on every push and pull request.

| Job | What it proves |
|---|---|
| Unit tests, Ubuntu, Python 3.11 / 3.12 / 3.13 / 3.14 | The engine, the targets' rules, the installer, `init` and `report`, with scripted tool stand-ins. No EDA tool is needed |
| Unit tests, Windows, Python 3.12 | The same where it applies; tests that run POSIX shell stand-ins skip with a reason (the open toolchain is Linux-only) |
| Clean install of the wheel | the wheel built from `tools/chipauto` installs into a fresh Python 3.11 environment, and the whole test suite passes against the installed package |
| Acceptance builds, one job per process | `scripts/setup-open-toolchain.sh` installs the pinned toolchain and that PDK from scratch; `scripts/acceptance.py` builds the counter and the PWM (exit 0) and the planted defects (each caught by its named check). The IHP job also runs the unit tests with real Yosys and Icarus. The summary table goes to the job summary and the HTML reports are uploaded ([acceptance projects](acceptance.md)) |

Tests that need a confidential kit skip themselves everywhere; no such data is ever fetched, cached or uploaded.
Third-party actions are pinned by commit SHA and the token is read-only.

## Images

`.github/workflows/image.yml` builds the [container image](install.md#container-image) for each process and follows
[docs/quickstart.md](quickstart.md) with it: an empty folder, the page's own commands, a non-root user and no network
(`scripts/quickstart_test.py`). It runs on pull requests that touch the image, and by hand.

It publishes nothing by itself. To publish, start the workflow by hand on `main` with **publish** ticked. All three
images must pass first, and the job then pushes exactly those images to `ghcr.io/noslacklabs/chipauto`, each under its process tag and
under a tag with the commit. New packages on ghcr.io start private; make them public once in the package settings.

Not in CI: macOS, Windows builds and ARM.

## First green run (19 Dec 2026)

Run 50442621580 (commit "CI: Windows-safe paths and cleanup, library path for the toolchain tests"): all six jobs passed. The counter job took under 5 minutes: toolchain install
69 s from an empty runner, unit tests with real tools 30 s (234 run), `counter-ihp` exit 0 in 87 s, the 0.8 ns copy
exit 1 in 82 s. The run before it had found two real problems, fixed in that commit: Windows paths in Tcl and
Verilog, and git's read-only files on Windows.

The per-process acceptance jobs and the image workflow are newer than that run and have not run on GitHub yet.
