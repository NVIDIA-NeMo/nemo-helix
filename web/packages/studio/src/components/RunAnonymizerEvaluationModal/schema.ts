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
  requireRoleModel,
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
    requireRoleModel(data.roleModels, JUDGE_ROLE, ctx);
  });

export type RunEvaluationFormData = z.infer<typeof runEvaluationFormSchema>;

export const DEFAULT_RUN_EVALUATION_FORM: RunEvaluationFormData = runEvaluationFormSchema.parse({});

const firstAlias = (selection: string | string[] | undefined): string | undefined => {
  if (Array.isArray(selection)) {
    return selection[0];
  }
  return selection;
};

export const runJudgeModels = (runJob: RunJob): string[] => {
  const request = runJob.spec?.request;
  const selected = request?.selected_models;
  const fallbackAlias =
    selected?.rewrite?.[REWRITE_EVALUATOR_ROLE] ||
    firstAlias(selected?.detection?.[ENTITY_VALIDATOR_ROLE]);
  const judgeAliases = new Set<string>();
  for (const role of EVALUATE_ROLES) {
    const alias = selected?.evaluate?.[role] || fallbackAlias;
    if (alias) {
      judgeAliases.add(alias);
    }
  }
  const models = (request?.model_configs ?? [])
    .filter((config) => judgeAliases.has(config.alias))
    .map((config) => config.model);
  return [...new Set(models)];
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
