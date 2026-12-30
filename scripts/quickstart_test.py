#!/usr/bin/env python3
"""Follow docs/quickstart.md in an empty folder with a ready-made image: its own commands, nothing added.

    scripts/quickstart_test.py --pdk ihp-sg13g2 [--engine docker] [--as-root]

The "docker run" line of step 1 and every command of steps 2 to 4 are taken from the page, so the page cannot drift
from what works. Two things differ: the shell reads the commands from a pipe instead of a keyboard, and the network is
off. Step 3 asks for the reader's own Verilog; this supplies a small design.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile

PAGE = Path(__file__).resolve().parents[1] / "docs/quickstart.md"
IMAGE = "ghcr.io/noslacklabs/chipauto"
READERS_DESIGN = """module top (input wire clk, input wire rst_n, input wire [3:0] a, input wire [3:0] b, output reg [4:0] sum,
            output reg parity);
    always @(posedge clk)
        if (!rst_n) begin sum <= 4'd0; parity <= 1'b0; end
        else begin sum <= a + b; parity <= ^a ^ ^b; end
endmodule
"""


def commands(text: str) -> tuple[list[str], str]:
    """The page's ``docker run`` command as words, and the shell commands of steps 2 to 4."""
    steps = re.split(r"^## (?=\d\. )", text, flags=re.M)[1:]
    fences = lambda step: re.findall(r"^```bash\n(.*?)^```", step, re.M | re.S)  # noqa: E731
    run = [line for block in fences(steps[0]) for line in block.splitlines() if line.startswith("docker run ")]
    if len(steps) < 4 or len(run) != 1:
        raise SystemExit("docs/quickstart.md no longer has steps 1 to 4 with one docker run line")
    script = "".join(block for step in steps[1:4] for block in fences(step.split("\n## ")[0]))
    return shlex.split(run[0]), script


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--pdk", default="ihp-sg13g2")
    parser.add_argument("--engine", default="docker", help="docker, podman or a compatible command")
    parser.add_argument("--as-root", action="store_true", help="leave out --user, as the page says for Podman")
    parser.add_argument("--keep", type=Path, help="use this new folder and keep it (default: a temporary one)")
    args = parser.parse_args()
    run, script = commands(PAGE.read_text(encoding="utf-8"))
    words = shlex.split(args.engine)
    skip = False
    for word in run[1:]:
        if skip:
            skip = False
        elif word == "-it":
            words += ["-i", "--network", "none"]
        elif word == "--user":
            skip = True
            words += [] if args.as_root else ["--user", f"{os.getuid()}:{os.getgid()}"]
        else:
            words.append(word.replace("$PWD", "{folder}").replace(f"{IMAGE}:ihp-sg13g2", f"{IMAGE}:{args.pdk.lower()}"))
    with tempfile.TemporaryDirectory() as tmp:
        folder = (args.keep or Path(tmp) / "chips").absolute()
        folder.mkdir()
        (folder / "top.v").write_text(READERS_DESIGN)
        print("+ " + " ".join(words) + "\n" + script, flush=True)
        done = subprocess.run([w.replace("{folder}", str(folder)) for w in words], input="set -e\n" + script, text=True,
                              cwd=folder)
        ok = done.returncode == 0
        for name in ("first-chip", "my-chip"):
            runs = sorted((folder / name / "builds").glob("run-*/result.json"))
            result = json.loads(runs[-1].read_text()) if runs else {}
            required = result.get("required_checks", [])
            passed = {c["id"] for s in result.get("stages", []) for c in s["checks"] if c["status"] == "PASS"}
            good = bool(required) and set(required) <= passed and result.get("pdk", args.pdk) == args.pdk
            owner = not runs or runs[-1].stat().st_uid == os.getuid()
            ok &= good and owner
            print(f"{name}: {len(set(required) & passed)} of {len(required)} required checks PASS; files owned by you: {owner}")
        print("QUICKSTART " + ("PASS" if ok else "FAIL") + f" ({args.pdk}, exit {done.returncode})")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
