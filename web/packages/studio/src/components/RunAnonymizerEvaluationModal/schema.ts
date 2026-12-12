// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { EvaluateRequest, ModelConfig, RunJob } from '@nemo/sdk/generated/anonymizer/schema';
import { anonymizerCreateEvaluateJobBodySpecConfigComputeDetectionValidityDefault } from '@nemo/sdk/generated/anonymizer/zod/anonymizer/anonymizerCreateEvaluateJob';
import {
  ENTITY_VALIDATOR_ROLE,
  EVALUATE_ROLES,
  JUDGE_ROLE,
  REWRITE_EVALUATOR_ROLE,
} from '@studio/routes/AnonymizerBuilderRoute/constants';
import {
  buildRoleModelConfig,
  roleModelSchema,
} from '@studio/routes/AnonymizerBuilderRoute/schema';
import { z } from 'zod';

export const JUDGE_SOURCE_RUN = 'run';
export const JUDGE_SOURCE_CUSTOM = 'custom';

const JUDGE_ALIAS = 'judge';

export const runEvaluationFormSchema = z
  .object({
    judgeSource: z.enum([JUDGE_SOURCE_RUN, JUDGE_SOURCE_CUSTOM]).default(JUDGE_SOURCE_RUN),
    computeDetectionValidity: z
      .boolean()
      .default(anonymizerCreateEvaluateJobBodySpecConfigComputeDetectionValidityDefault),
    roleModels: z.record(z.string(), roleModelSchema).default({}),
  })
  .superRefine((data, ctx) => {
    if (data.judgeSource !== JUDGE_SOURCE_CUSTOM) {
      return;
    }
    const judge = data.roleModels[JUDGE_ROLE];
    if (!judge?.model || !judge?.provider) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        path: ['roleModels', JUDGE_ROLE, 'modelId'],
        message: 'Select a model',
      });
    }
  });

export type RunEvaluationFormData = z.infer<typeof runEvaluationFormSchema>;

const firstAlias = (selection: string | string[] | undefined): string | undefined => {
  if (Array.isArray(selection)) {
    return selection[0];
  }
  return selection;
};

export const runJudgeModel = (runJob: RunJob): string | undefined => {
  const request = runJob.spec?.request;
  const selected = request?.selected_models;
  const alias =
    selected?.rewrite?.[REWRITE_EVALUATOR_ROLE] ??
    firstAlias(selected?.detection?.[ENTITY_VALIDATOR_ROLE]);
  if (!alias) {
    return undefined;
  }
  return request?.model_configs?.find((config) => config.alias === alias)?.model;
};

const unusedJudgeAlias = (modelConfigs: readonly ModelConfig[]): string => {
  const taken = new Set(modelConfigs.map((config) => config.alias));
  let alias = JUDGE_ALIAS;
  for (let suffix = 2; taken.has(alias); suffix += 1) {
    alias = `${JUDGE_ALIAS}-${suffix}`;
  }
  return alias;
};

export const buildEvaluateRequest = (
  runJob: RunJob,
  form: RunEvaluationFormData
): EvaluateRequest => {
  const request: EvaluateRequest = { job: runJob.name };
  if (form.computeDetectionValidity) {
    request.config = { compute_detection_validity: true };
  }
  if (form.judgeSource !== JUDGE_SOURCE_CUSTOM) {
    return request;
  }

  const runModelConfigs = runJob.spec?.request?.model_configs ?? [];
  const alias = unusedJudgeAlias(runModelConfigs);
  request.model_configs = [
    ...runModelConfigs,
    { alias, ...buildRoleModelConfig(JUDGE_ROLE, form.roleModels[JUDGE_ROLE]) },
  ];
  request.selected_models = {
    evaluate: Object.fromEntries(EVALUATE_ROLES.map((role) => [role, alias])),
  };
  return request;
};
