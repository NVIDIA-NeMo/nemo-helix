// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { TraceRunSource } from '@nemo/sdk/generated/platform/schema';

export const TRACE_RUN_SOURCE_LABELS: Record<TraceRunSource, string> = {
  scheduled: 'Scheduled',
  job: 'Job',
  evaluation: 'Evaluation',
  live: 'Live',
};
