# Continuous integration

`.github/workflows/ci.yml` runs on every push and pull request.

| Job | What it proves |
|---|---|
| Unit tests, Ubuntu, Python 3.11 / 3.12 / 3.13 / 3.14 | The engine, both targets' rules, the installer, `init` and `report`, with scripted tool stand-ins. No EDA tool and no SCL kit is needed |
| Unit tests, Windows, Python 3.12 | The same where it applies; tests that run POSIX shell stand-ins skip with a reason (the open toolchain is Linux-only) |
| Clean install of the wheel | the wheel built from `tools/chipflow` installs into a fresh Python 3.11 environment, and the whole test suite passes against the installed package |
| Acceptance builds | `scripts/setup-open-toolchain.sh` installs the pinned toolchain from scratch; the unit tests run again with real Yosys and Icarus; `scripts/acceptance.py` builds counter-ihp and pwm-ihp (exit 0) and the two planted defects (exit 1, each caught by its named checks). The summary table goes to the job summary and the HTML reports are uploaded ([acceptance projects](acceptance.md)) |

Tests that need the confidential SCL kit skip themselves everywhere; the kit is never fetched, cached or uploaded.
Third-party actions are pinned by commit SHA and the token is read-only.

Not in CI: the Docker image (7.9 GB; build it with `docker build -f docker/Dockerfile .`), the SCL build
(needs the kit) and macOS.

## First green run (19 Dec 2026)

Run 50442621580 (commit "CI: Windows-safe paths and cleanup, library path for the toolchain tests"): all six jobs passed. The counter job took under 5 minutes: toolchain install
69 s from an empty runner, unit tests with real tools 30 s (234 run), `counter-ihp` exit 0 in 87 s, the 0.8 ns copy
exit 1 in 82 s. The run before it had found two real problems, fixed in that commit: Windows paths in Tcl and
Verilog, and git's read-only files on Windows.
