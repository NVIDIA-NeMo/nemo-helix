// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { ExperimentResponse } from '@nemo/sdk/generated/platform/schema';

/**
 * Orders experiments for the model evaluation form's picker: the ones a model evaluation belongs in
 * first, the agent experiments after.
 *
 * An experiment's type is a hint, not a rule, so nothing is filtered out — an agent experiment is
 * still a valid choice, just not the likely one. Untyped experiments, including every one created
 * before the type existed, sort with the matching ones since there is nothing to say they don't fit.
 * Each group keeps the order it arrived in.
 */
export const orderExperimentsForModels = (
  experiments: ExperimentResponse[]
): ExperimentResponse[] => [
  ...experiments.filter((experiment) => experiment.type !== 'agent'),
  ...experiments.filter((experiment) => experiment.type === 'agent'),
];
