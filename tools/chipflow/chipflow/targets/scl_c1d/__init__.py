"""SCL C1D 1.2 um target: chipflow's own Yosys, OpenROAD and KLayout flow on the 2x2 mm frame.

Everything specific to this process lives here: the loader of the process
profile (``profile-0.1.0.toml``: pad frame, layers, vias, rails, assembly and
P&R values) and the stages that use it. The profile itself holds confidential
kit values and is supplied by the user. The shared engine (project contract,
runner, result contract, elaboration and netlist checks) stays in
``chipflow.config``, ``chipflow.runner`` and ``chipflow.stages``.

Its routing model is the process's two metal layers (``metal1``/``metal2``);
designs on multi-metal open PDKs use the ``librelane`` target instead.
"""
from chipflow.runner.results import MINIMUM_REQUIRED_ARTIFACTS, MINIMUM_REQUIRED_CHECKS

PROFILE = "targets/scl_c1d/profile-0.1.0.toml"
REQUIRED_CHECKS = MINIMUM_REQUIRED_CHECKS
REQUIRED_ARTIFACTS = MINIMUM_REQUIRED_ARTIFACTS
