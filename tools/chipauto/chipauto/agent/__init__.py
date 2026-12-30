"""Agent support: attempt workspaces, a spec guard, a rule-based retry loop, an MCP server and a run log.

The split every part keeps: an agent may change the implementation (RTL, flow tuning and, when allowed, the
floorplan) but never the specification (clock, reset, I/O constraints, technology, tests and testbenches).
"""
