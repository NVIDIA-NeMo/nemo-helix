# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import sys

from nemo_anonymizer_plugin.tasks.anonymizer.evaluate import evaluate
from nemo_anonymizer_plugin.tasks.anonymizer.shutdown import configure_shutdown_handling

if __name__ == "__main__":
    configure_shutdown_handling()
    sys.exit(evaluate())
