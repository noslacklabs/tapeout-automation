# S8

S8 is a bit-serial 8-bit CPU and the first design taken through the `scl_c1d` target. This directory holds its
project file, pad map, smoke testbench and verification runner.

The CPU source, `rtl/s8.v`, is private and is not in this repository. `chipflow validate` and `chipflow build` stop
with `project.sources is not an existing file: rtl/s8.v` until a copy is in place; git ignores `rtl/` here so that a
local copy is not committed. For an SCL project that is complete in this repository, use
[counter-scl](../counter-scl) or [pwm-scl](../pwm-scl).
