"""Point ChipAuto at the invented SCL profile in ``data``; import this before anything that loads the profile.

The real profile holds confidential kit values and is not in the repository.
"""
import os
from pathlib import Path

os.environ["CHIPAUTO_SCL_PROFILE"] = str(Path(__file__).resolve().parent / "data" / "scl_profile_standin.toml")
# A shell that sourced the installed toolchain's env.sh must not change what the tests see.
for _name in ("CHIPAUTO_TOOLCHAIN", "CHIPAUTO_HOME", "CHIPAUTO_PDK"):
    os.environ.pop(_name, None)
