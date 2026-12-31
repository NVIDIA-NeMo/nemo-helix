# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tells by exit code whether the NeMo Gym this interpreter finds is a 0.7 release.

:func:`~nhx_evals_sdk.agent_eval.runtimes.gym.process.is_gym_0_7` runs this file with Gym's own interpreter, so it
can only import the standard library. It finds Gym without importing it, because that import is slow and has side
effects.
"""

import sys
from importlib.util import find_spec
from pathlib import Path

GYM_0_7_EXIT_CODE = 0
#: Not 1, which Python also exits with when the check itself fails.
OTHER_GYM_EXIT_CODE = 3


def main() -> int:
    spec = find_spec("nemo_gym")
    if spec is None or spec.submodule_search_locations is None:
        sys.exit("NeMo Gym is not installed here")
    # The Gym after 0.7 added the `rollouts` package.
    has_rollouts = any(Path(location, "rollouts").is_dir() for location in spec.submodule_search_locations)
    return OTHER_GYM_EXIT_CODE if has_rollouts else GYM_0_7_EXIT_CODE


if __name__ == "__main__":
    sys.exit(main())
