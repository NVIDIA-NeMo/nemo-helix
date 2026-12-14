// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { GenerateJob } from '@nemo/sdk/generated/safe-synthesizer/schema';

const CANCELLABLE_STATUSES: GenerateJob['status'][] = [
  'created',
  'queued',
  'pending',
  'active',
  'pausing',
  'paused',
  'resuming',
];

export const isCancellableJob = (status: GenerateJob['status']) => {
  return CANCELLABLE_STATUSES.includes(status);
};

export const isDeletableJob = (status: GenerateJob['status']) => {
  return (
    status === 'completed' ||
    status === 'error' ||
    status === 'cancelled' ||
    status === 'creation_pending'
  );
};
