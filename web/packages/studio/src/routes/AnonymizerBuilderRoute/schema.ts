// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  INFERENCE_PARAMETER_FIELDS,
  type InferenceParameterField,
} from '@nemo/common/src/components/ModelSelectV2/InferenceParameters';
import {
  capReasoningBudget,
  type ReasoningSetting,
} from '@nemo/common/src/components/ReasoningSelect';
import { generateDefaultName } from '@nemo/common/src/utils/generateDefaultName';
import type {
  AnonymizerConfigInput,
  ModelConfig,
  PreviewRequest,
  Rewrite,
  RunJobRequest,
  SelectedModelsOverrides,
} from '@nemo/sdk/generated/anonymizer/schema';
import type { InferenceParams } from '@nemo/sdk/generated/platform/schema';
import {
  activeRolesForStrategy,
  ANNOTATE_DEFAULT_TEMPLATE,
  BUILTIN_DETECTOR_VALUE,
  DETECTION_ROLES,
  DETECTOR_ROLE,
  DEFAULT_MODEL_TEMPERATURE,
  DEFAULT_MODEL_TIMEOUT_SECONDS,
  DEFAULT_MODEL_TOP_P,
  roleMaxTokens,
  DEFAULT_PREVIEW_ROWS,
  MAX_PREVIEW_ROWS,
  ENTITY_MODE_AUTO,
  ENTITY_MODE_CUSTOM,
  HASH_ALGORITHM_DEFAULT,
  HASH_ALGORITHM_VALUES,
  HASH_DEFAULT_DIGEST_LENGTH,
  HASH_DEFAULT_TEMPLATE,
  PRIVACY_GOAL_MODE_CUSTOM,
  PRIVACY_GOAL_MODE_DEFAULT,
  REDACT_DEFAULT_TEMPLATE,
  REPLACE_ROLE,
  REWRITE_DEFAULT_MAX_REPAIR_ROUNDS,
  REWRITE_MIN_MAX_REPAIR_ROUNDS,
  REWRITE_ROLES,
  RISK_TOLERANCE_DEFAULT,
  RISK_TOLERANCE_ORDER,
  SOURCE_TYPE_DATASET,
  STRATEGY_ANNOTATE,
  STRATEGY_HASH,
  STRATEGY_REDACT,
  STRATEGY_REWRITE,
  STRATEGY_SUBSTITUTE,
  supportsSamplingParams,
} from '@studio/routes/AnonymizerBuilderRoute/constants';
import { trimToUndefined } from '@studio/util/strings';
import { z } from 'zod';

export const roleModelSchema = z.object({
  modelId: z.string().default(''),
  model: z.string().default(''),
  provider: z.string().default(''),
  params: z.custom<Partial<InferenceParams>>().optional(),
  reasoning: z.custom<ReasoningSetting>().optional(),
  maxTokensLimit: z.number().optional(),
  reasoningBudgetMinimum: z.number().optional(),
});

export type RoleModel = z.infer<typeof roleModelSchema>;

export interface RoleModelsFormData {
  roleModels: Record<string, RoleModel>;
}

export const requireRoleModel = (
  roleModels: Record<string, RoleModel>,
  role: string,
  ctx: z.RefinementCtx
) => {
  const roleModel = roleModels[role];
  if (!roleModel?.model || !roleModel?.provider) {
    ctx.addIssue({
      code: z.ZodIssueCode.custom,
      path: ['roleModels', role, 'modelId'],
      message: 'Select a model',
    });
  }
};

export const anonymizerFormSchema = z
  .object({
    name: z.string().optional(),
    sourceType: z.enum(['url', 'dataset']),
    source: z.string().trim().min(1, 'A data source is required'),
    strategy: z.enum(['substitute', 'redact', 'annotate', 'hash', 'rewrite']),
    previewRows: z.number().int().min(1).max(MAX_PREVIEW_ROWS),
    textColumn: z.string().optional(),
    dataSummary: z.string().optional(),
    entityMode: z.enum([ENTITY_MODE_CUSTOM, 'auto']),
    includeDefaultEntities: z.boolean(),
    entityLabels: z.array(z.string()),
    redactTemplate: z.string(),
    redactNormalizeLabel: z.boolean(),
    annotateTemplate: z.string(),
    hashAlgorithm: z.enum(HASH_ALGORITHM_VALUES),
    hashDigestLength: z.number().int().min(6).max(64),
    hashTemplate: z.string(),
    privacyGoalMode: z.enum([PRIVACY_GOAL_MODE_DEFAULT, PRIVACY_GOAL_MODE_CUSTOM]),
    privacyProtect: z.string(),
    privacyPreserve: z.string(),
    rewriteInstructions: z.string(),
    riskTolerance: z.enum(RISK_TOLERANCE_ORDER),
    maxRepairRounds: z.number().int().min(REWRITE_MIN_MAX_REPAIR_ROUNDS),
    strictEntityProtection: z.boolean(),
    roleModels: z.record(z.string(), roleModelSchema),
  })
  .superRefine((data, ctx) => {
    for (const role of activeRolesForStrategy(data.strategy)) {
      // The entity detector may be the UI-only built-in sentinel, which needs no model/provider
      // (the request simply omits entity_detector so the service runs its in-process GLiNER2).
      if (role === DETECTOR_ROLE && usesBuiltinDetector(data)) {
        continue;
      }
      requireRoleModel(data.roleModels, role, ctx);
    }

    // Without this the request would carry no detect config and the server would fall back to
    // its own defaults — the opposite of the restricted set Custom mode promises.
    if (
      data.entityMode === ENTITY_MODE_CUSTOM &&
      !data.includeDefaultEntities &&
      !data.entityLabels.length
    ) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        path: ['entityLabels'],
        message: 'Select at least one entity label, or include the available entities',
      });
    }
  });

export type AnonymizerFormData = z.infer<typeof anonymizerFormSchema>;

/**
 * True when the entity-detector role holds the built-in-GLiNER2 sentinel. In that case the role
 * takes no workspace model: validation skips it and the request builder omits entity_detector so
 * the service falls back to its in-process detector.
 */
export const usesBuiltinDetector = (form: AnonymizerFormData): boolean =>
  form.roleModels[DETECTOR_ROLE]?.modelId === BUILTIN_DETECTOR_VALUE;

export const getAnonymizerFormDefaults = (): AnonymizerFormData => ({
  name: generateDefaultName(),
  sourceType: SOURCE_TYPE_DATASET,
  source: '',
  strategy: STRATEGY_SUBSTITUTE,
  previewRows: DEFAULT_PREVIEW_ROWS,
  textColumn: '',
  dataSummary: '',
  entityMode: ENTITY_MODE_AUTO,
  includeDefaultEntities: true,
  entityLabels: [],
  redactTemplate: REDACT_DEFAULT_TEMPLATE,
  redactNormalizeLabel: true,
  annotateTemplate: ANNOTATE_DEFAULT_TEMPLATE,
  hashAlgorithm: HASH_ALGORITHM_DEFAULT,
  hashDigestLength: HASH_DEFAULT_DIGEST_LENGTH,
  hashTemplate: HASH_DEFAULT_TEMPLATE,
  privacyGoalMode: PRIVACY_GOAL_MODE_DEFAULT,
  privacyProtect: '',
  privacyPreserve: '',
  rewriteInstructions: '',
  riskTolerance: RISK_TOLERANCE_DEFAULT,
  maxRepairRounds: REWRITE_DEFAULT_MAX_REPAIR_ROUNDS,
  strictEntityProtection: false,
  roleModels: {},
});

const withTemplate = <T extends object>(base: T, template: string): T => {
  const trimmed = template.trim();
  return trimmed ? { ...base, format_template: trimmed } : base;
};

const buildReplaceConfig = (form: AnonymizerFormData): AnonymizerConfigInput['replace'] => {
  const replace = ((): object => {
    switch (form.strategy) {
      case STRATEGY_REDACT:
        return withTemplate(
          { kind: STRATEGY_REDACT, normalize_label: form.redactNormalizeLabel },
          form.redactTemplate
        );
      case STRATEGY_ANNOTATE:
        return withTemplate({ kind: STRATEGY_ANNOTATE }, form.annotateTemplate);
      case STRATEGY_HASH:
        return withTemplate(
          {
            kind: STRATEGY_HASH,
            algorithm: form.hashAlgorithm,
            digest_length: form.hashDigestLength,
          },
          form.hashTemplate
        );
      default:
        return { kind: STRATEGY_SUBSTITUTE };
    }
  })();
  return replace as AnonymizerConfigInput['replace'];
};

const buildRewriteConfig = (form: AnonymizerFormData): Rewrite => {
  const rewrite: Rewrite = {
    risk_tolerance: form.riskTolerance,
    max_repair_iterations: form.maxRepairRounds,
    strict_entity_protection: form.strictEntityProtection,
  };

  const instructions = trimToUndefined(form.rewriteInstructions);
  if (instructions) {
    rewrite.instructions = instructions;
  }
  if (form.privacyGoalMode === PRIVACY_GOAL_MODE_CUSTOM) {
    rewrite.privacy_goal = {
      protect: form.privacyProtect.trim(),
      preserve: form.privacyPreserve.trim(),
    };
  }

  return rewrite;
};

/**
 * entity_labels replaces the default set server-side, so "include defaults" has to send the
 * defaults alongside the custom picks. Omitted entirely when the selection adds nothing, which
 * leaves the server on its own defaults.
 */
const buildDetectConfig = (
  form: AnonymizerFormData,
  defaultEntityLabels: string[]
): AnonymizerConfigInput['detect'] => {
  if (form.entityMode !== ENTITY_MODE_CUSTOM) {
    return undefined;
  }

  const labels = form.includeDefaultEntities
    ? [...new Set([...defaultEntityLabels, ...form.entityLabels])]
    : form.entityLabels;

  if (!labels.length) {
    return undefined;
  }
  if (form.includeDefaultEntities && labels.length === new Set(defaultEntityLabels).size) {
    return undefined;
  }

  return { entity_labels: labels };
};

/**
 * Sampling params are dropped for the GLiNER detector rather than merely hidden, so a role that
 * once held them (or a strategy switch) can't leave them on a model that ignores them.
 */
const buildRoleParams = (
  role: string,
  overrides: Partial<InferenceParams> = {},
  reasoning: ReasoningSetting | undefined,
  maxTokensLimit: number | undefined,
  reasoningBudgetMinimum: number | undefined,
  includeDefaultTimeout = true
): Record<string, unknown> => {
  const defaultTimeout = includeDefaultTimeout ? { timeout: DEFAULT_MODEL_TIMEOUT_SECONDS } : {};
  if (!supportsSamplingParams(role)) {
    const kept = Object.entries(overrides).filter(
      ([key]) => !INFERENCE_PARAMETER_FIELDS.includes(key as InferenceParameterField)
    );
    return { ...defaultTimeout, ...Object.fromEntries(kept) };
  }

  // Data Designer rejects unknown inference parameters and sends extra_body keys at the top level.
  const maxTokens = roleMaxTokens(overrides.max_tokens, maxTokensLimit);
  const cappedReasoning = capReasoningBudget(reasoning, maxTokens, reasoningBudgetMinimum);
  const reasoningBody = cappedReasoning ? { extra_body: { reasoning: cappedReasoning } } : {};
  return {
    ...defaultTimeout,
    temperature: DEFAULT_MODEL_TEMPERATURE,
    top_p: DEFAULT_MODEL_TOP_P,
    ...overrides,
    max_tokens: maxTokens,
    ...reasoningBody,
  };
};

export const buildRoleModelConfig = (
  role: string,
  roleModel: RoleModel | undefined,
  includeDefaultTimeout = true
): Omit<ModelConfig, 'alias'> => ({
  model: roleModel?.model.trim() ?? '',
  provider: roleModel?.provider.trim() ?? '',
  inference_parameters: buildRoleParams(
    role,
    roleModel?.params,
    roleModel?.reasoning,
    roleModel?.maxTokensLimit,
    roleModel?.reasoningBudgetMinimum,
    includeDefaultTimeout
  ) as ModelConfig['inference_parameters'],
});

export const buildAnonymizerJobRequest = (
  form: AnonymizerFormData,
  defaultEntityLabels: string[] = [],
  { includeDefaultModelTimeout = true }: { includeDefaultModelTimeout?: boolean } = {}
): RunJobRequest => {
  const config: AnonymizerConfigInput =
    form.strategy === STRATEGY_REWRITE
      ? { rewrite: buildRewriteConfig(form) }
      : { replace: buildReplaceConfig(form) };

  const detect = buildDetectConfig(form, defaultEntityLabels);
  if (detect) {
    config.detect = detect;
  }

  const aliasByModel = new Map<string, string>();
  const modelConfigs: ModelConfig[] = [];
  const aliasForRole: Record<string, string> = {};

  const builtinDetector = usesBuiltinDetector(form);

  for (const role of activeRolesForStrategy(form.strategy)) {
    // The built-in detector carries no model: skip it so no ModelConfig/alias is emitted and
    // entity_detector is omitted from selected_models (how the service picks its in-process path).
    if (role === DETECTOR_ROLE && builtinDetector) {
      continue;
    }
    const modelConfig = buildRoleModelConfig(
      role,
      form.roleModels[role],
      includeDefaultModelTimeout
    );
    const key = `${modelConfig.provider}::${modelConfig.model}::${JSON.stringify(modelConfig.inference_parameters)}`;
    let alias = aliasByModel.get(key);
    if (!alias) {
      alias = `model-${aliasByModel.size + 1}`;
      aliasByModel.set(key, alias);
      modelConfigs.push({ alias, ...modelConfig });
    }
    aliasForRole[role] = alias;
  }

  const toRoleMap = (roles: string[]) =>
    Object.fromEntries(
      roles.filter((role) => role in aliasForRole).map((role) => [role, aliasForRole[role]])
    );

  const selectedModels: SelectedModelsOverrides = { detection: toRoleMap(DETECTION_ROLES) };
  if (form.strategy === STRATEGY_REWRITE) {
    selectedModels.rewrite = toRoleMap(REWRITE_ROLES);
  }
  if (form.strategy === STRATEGY_REWRITE || form.strategy === STRATEGY_SUBSTITUTE) {
    selectedModels.replace = { [REPLACE_ROLE]: aliasForRole[REPLACE_ROLE] };
  }

  return {
    name: trimToUndefined(form.name),
    spec: {
      config,
      data: {
        source: form.source.trim(),
        text_column: trimToUndefined(form.textColumn),
        data_summary: trimToUndefined(form.dataSummary),
      },
      model_configs: modelConfigs,
      selected_models: selectedModels,
    },
  };
};

export const buildAnonymizerPreviewRequest = (
  form: AnonymizerFormData,
  defaultEntityLabels: string[] = []
): PreviewRequest => ({
  ...buildAnonymizerJobRequest(form, defaultEntityLabels, { includeDefaultModelTimeout: false })
    .spec,
  num_records: form.previewRows,
});
