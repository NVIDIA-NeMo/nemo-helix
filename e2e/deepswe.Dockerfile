# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# Pin WORKER_IMAGE to the matching nhx-tasks CPU manifest digest.
ARG WORKER_IMAGE
FROM ${WORKER_IMAGE}
COPY --chown=1000:1000 e2e/deepswe.py /opt/deepswe/e2e/deepswe.py
COPY --chown=1000:1000 plugins/nemo-evals/examples/deepswe_gym/*.py /opt/deepswe/plugins/nemo-evals/examples/deepswe_gym/
RUN /app/.venv/bin/python /opt/deepswe/e2e/deepswe.py --help >/dev/null
ENTRYPOINT ["/app/.venv/bin/python", "/opt/deepswe/e2e/deepswe.py"]
