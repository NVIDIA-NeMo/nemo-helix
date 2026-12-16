---
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

description: Sandboxed host runtime for NeMo Gym environments in GRPO training, part of NeMo Helix
labels: [NeMo]
---
## NeMo Helix Gym Host Container for RL Training

This container runs NeMo Gym environments inside the sandbox a NeMo Helix GRPO
training job provisions. It carries the NeMo Gym version the NeMo Helix RL
training container runs, the sandbox host runtime, and prefetched environments
for the policy model server and the built-in math environment. Build custom
Gym environment images from it.

### Resources

[Documentation](https://docs.nvidia.com/nemo-helix)

[NeMo Helix on GitHub](https://github.com/NVIDIA-NeMo/nemo-helix)

### License

This container is licensed under the [Apache License 2.0](https://github.com/NVIDIA-NeMo/nemo-helix/blob/main/LICENSE).
