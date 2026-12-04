// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { FilterTree } from '@nemo/common/src/api/filterOperators';
import type { EvaluateJobsListFilter } from '@nemo/sdk/generated/evals/schema';

const AGENT_TARGET_FORMATS = ['generic', 'nemo_agent_toolkit'];

/**
 * Evaluate jobs run against a model, leaving out the ones an agent evaluation started: what the
 * Model Evaluations list shows. `$nin` alone drops runs whose spec names no target, so the null
 * branch keeps those.
 */
export const NOT_AGENT_TRIGGERED: FilterTree<EvaluateJobsListFilter> = {
  $or: [
    { 'spec.target.format': { $nin: AGENT_TARGET_FORMATS } },
    { 'spec.target.format': { $eq: null } },
  ],
};
