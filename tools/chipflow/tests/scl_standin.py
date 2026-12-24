"""Point chipflow at the invented SCL profile in ``data``; import this before anything that loads the profile.

The real profile holds confidential kit values and is not in the repository.
"""
import os
from pathlib import Path

os.environ["CHIPFLOW_SCL_PROFILE"] = str(Path(__file__).resolve().parent / "data" / "scl_profile_standin.toml")
