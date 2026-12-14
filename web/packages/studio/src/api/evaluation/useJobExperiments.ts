// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { EvaluateJob } from '@nemo/sdk/generated/evals/schema';
import { useGetEvaluation } from '@nemo/sdk/generated/platform/evaluations';
import type { ExperimentReference } from '@nemo/sdk/generated/platform/schema';
import { intakeEvaluationName } from '@studio/api/evaluation/utils';

const NO_EXPERIMENTS: ExperimentReference[] = [];

/**
 * The Experiments a model-evaluation job belongs to.
 *
 * A job has no experiment of its own. It reaches one only when it published its results to an Intake
 * Evaluation (`spec.publication.intake.evaluation_name`), and that Evaluation belongs to the Experiment(s).
 * A job that never published, or whose Evaluation is gone, has none, so this returns an empty list.
 */
export const useJobExperiments = (
  workspace: string,
  job: EvaluateJob | undefined
): ExperimentReference[] => {
  const evaluationName = intakeEvaluationName(job?.spec?.publication?.intake);
  const { data: evaluation } = useGetEvaluation(workspace, evaluationName ?? '', {
    // No retry: a deleted or not-yet-created evaluation 404s, which just means no experiments.
    query: { enabled: !!workspace && !!evaluationName, retry: false },
  });
  return evaluation?.experiments ?? NO_EXPERIMENTS;
};
