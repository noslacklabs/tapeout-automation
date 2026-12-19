"""Scripted MCP client: plays the agent in the guided flow, with fixed answers instead of a model.

    python3 scripts/guided-demo/client.py WORK_DIR WORK_DIR/mcp-log.jsonl scripts/guided-demo/pwm_top.v scripts/guided-demo/pwm_top_tb.v

Needs the toolchain (CHIPFLOW_TOOLCHAIN) for the builds. It starts `chipflow mcp --root WORK_DIR`, accepts the
example spec, creates the draft, writes the PWM RTL and testbench through write_file, builds until exit 0,
finishes the draft and runs agent_loop. No model is called.
"""
import json, subprocess, sys, time
root, log = sys.argv[1], sys.argv[2]
proc = subprocess.Popen([sys.executable, "-m", "chipflow", "mcp", "--root", root, "--log", log],
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
n = 0
def rpc(method, params=None):
    global n; n += 1
    proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": n, "method": method, "params": params or {}}) + "\n"); proc.stdin.flush()
    reply = json.loads(proc.stdout.readline())
    if "error" in reply: raise SystemExit(f"{method}: {reply['error']}")
    return reply["result"]
def tool(name, **args):
    t = time.time(); r = rpc("tools/call", {"name": name, "arguments": args})
    text = r["content"][0]["text"]
    print(f"--- {name} ({time.time()-t:.0f}s) error={r['isError']}\n{text[:700]}")
    return r
init = rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "script", "version": "0"}})
print("server:", init["serverInfo"], "capabilities:", init["capabilities"])
proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n"); proc.stdin.flush()
print("tools:", [t["name"] for t in rpc("tools/list")["tools"]])
print("prompts:", [p["name"] for p in rpc("prompts/list")["prompts"]])
prompt = rpc("prompts/get", {"name": "design_chip", "arguments": {"idea": "a 4-bit PWM", "target": "librelane"}})
print("prompt starts:", prompt["messages"][0]["content"]["text"][:200].replace("\n", " | "))
q = tool("spec_questions", target="librelane")
spec = q["structuredContent"]["example"]          # the "person" accepted the example answers
bad = spec.replace('period_ns = 20.0', 'period_ns = -1').replace('name = "duty"', 'name = "module"')
tool("check_spec", spec=bad)
tool("check_spec", spec=spec)
tool("create_project", spec=spec, directory="pwm-guided")
tool("write_file", attempt="pwm-guided", path="chip.toml", content="x")  # refused: spec lives in spec.toml
tool("build", project="pwm-guided")                                      # skeleton: tests fail
rtl = open(sys.argv[3]).read(); tb = open(sys.argv[4]).read()
tool("write_file", attempt="pwm-guided", path="rtl/pwm_top.v", content=rtl)
tool("write_file", attempt="pwm-guided", path="tb/pwm_top_tb.v", content=tb)
r = tool("build", project="pwm-guided")
assert r["structuredContent"]["exit_code"] == 0, "the finished design should pass"
tool("finish_project", project="pwm-guided")
tool("write_file", attempt="pwm-guided", path="rtl/pwm_top.v", content=rtl)  # refused now: no longer a draft
tool("agent_loop", project="pwm-guided", max_attempts=1)
proc.stdin.close(); proc.wait()
