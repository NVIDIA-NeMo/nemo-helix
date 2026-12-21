// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { generateDefaultName } from '@nemo/common/src/utils/generateDefaultName';
import { isPlainObject } from '@nemo/common/src/utils/isPlainObject';
import type {
  AutomodelJobInput,
  AutomodelJobsJobRequest,
  AutomodelTrainingSpecTrainingType,
  RlDPOTraining,
  RlGRPOTraining,
  RlJobInput,
  RlJobsJobRequest,
  UnslothJobInput,
  IntegrationsSpec,
  UnslothJobsJobRequest,
  CustomizationJobTemplate,
} from '@nemo/sdk/generated/customizer/schema';
import { RlGRPOTrainingFinetuningType } from '@nemo/sdk/generated/customizer/schema/RlGRPOTrainingFinetuningType';
import { CustomizationCreateAutomodelJobBody } from '@nemo/sdk/generated/customizer/zod/automodel-jobs';
import { CustomizationCreateRlJobBody } from '@nemo/sdk/generated/customizer/zod/rl-jobs';
import { CustomizationCreateUnslothJobBody } from '@nemo/sdk/generated/customizer/zod/unsloth-jobs';
import {
  CustomizationBackend,
  getCustomizationBackend,
  toCustomizationBackend,
  isAutomodelSpec,
  isRlSpec,
  isUnslothSpec,
  type CustomizationJob,
} from '@studio/util/customizationBackend';
import type { TrainingType } from '@studio/util/customizerSchema';
import {
  AUTOMODEL_DEFAULT_SPEC,
  RL_DPO_DEFAULT_SPEC,
  RL_GRPO_DEFAULT_SPEC,
  UNSLOTH_DEFAULT_SPEC,
  learningRateDefault,
  withoutDefaultLearningRate,
} from '@studio/util/forms/specDefaults';
import { z } from 'zod';

/**
 * GRPO-only hyperparameters, kept in their own namespace because `rl.training` holds
 * a single object shared with the DPO form. Derived from `RlGRPOTraining` so the form
 * cannot drift from the API — field docs come from the generated schema.
 */
/**
 * GRPO-only form state: the spec's GRPO arm plus the two fields that exist only in the UI.
 *
 * A field the form has no control for is inert — `formToRlCreate` picks what it sends.
 */
export interface GrpoFormFields extends RlGRPOTraining {
  /** 'grpo' shows the GRPO form sections; 'dpo' shows DPO sections. Maps to training.type on submit. */
  trainingType: RlDPOTraining['type'] | RlGRPOTraining['type'];
  /** Fileset reference for the NeMo Gym reward environment. */
  environmentFileset: string;
}

export interface CustomizationFormFields {
  backend: CustomizationBackend;
  outputName: string;
  description: string;
  automodel: AutomodelJobInput;
  unsloth: UnslothJobInput;
  rl: RlJobInput;
  grpo: GrpoFormFields;
}

type DatasetFieldName = 'automodel.dataset.training' | 'unsloth.dataset.path' | 'rl.dataset';

/** Each backend keeps the training dataset reference under a different path. */
export const DATASET_FIELD_BY_BACKEND: Record<CustomizationBackend, DatasetFieldName> = {
  automodel: 'automodel.dataset.training',
  unsloth: 'unsloth.dataset.path',
  rl: 'rl.dataset',
};

/**
 * The subset of the form these predicates read.
 *
 * Stated structurally rather than as `Partial<CustomizationFormFields>` so that
 * callers watching two or three individual fields can pass what they have —
 * `Partial` only loosens the top level, which would force a cast at every call
 * site. `CustomizationFormFields` satisfies this shape.
 */
export interface FinetuningTypeSource {
  backend: CustomizationBackend;
  automodel?: { training?: { finetuning_type?: string } };
  unsloth?: { training?: { finetuning_type?: string }; output?: { save_method?: string } };
  grpo?: { trainingType?: string; finetuning_type?: string };
}

/**
 * The active backend's `finetuning_type`, or undefined when it has none.
 *
 * The field lives at a different path per backend, and RL keeps it in the
 * form-only `grpo` namespace rather than on `rl.training` (see `GrpoFormFields`).
 * DPO has no `finetuning_type` at all — it is always full-weight.
 */
export const getActiveFinetuningType = (fields: FinetuningTypeSource): string | undefined => {
  switch (fields.backend) {
    case 'automodel':
      return fields.automodel?.training?.finetuning_type;
    case 'unsloth':
      return fields.unsloth?.training?.finetuning_type;
    case 'rl':
      return fields.grpo?.trainingType === 'grpo' ? fields.grpo?.finetuning_type : undefined;
    default:
      return undefined;
  }
};

/**
 * Whether the run's **output** is a separately deployable LoRA adapter.
 *
 * Deliberately narrower than "trains with LoRA": `lora_merged` uses LoRA during
 * training but merges the result into full weights, so its output is a normal
 * model, not an adapter. Anything reasoning about how the output gets *served*
 * wants this predicate; anything deciding whether to show LoRA hyperparameter
 * controls wants the broader test and must not use it.
 *
 * `finetuning_type` alone is not enough for unsloth. Automodel spends a separate
 * `finetuning_type` on the distinction (`lora` vs `lora_merged`), but unsloth
 * expresses it at save time instead: `finetuning_type: 'lora'` with
 * `save_method: 'merged_16bit' | 'merged_4bit'` trains an adapter and then merges
 * it into the base, emitting full weights. Mirrors `is_lora_adapter` in
 * `nemo_unsloth_plugin/schema.py`, which is the authority the job itself uses.
 */
export const producesAdapter = (fields: FinetuningTypeSource): boolean => {
  if (getActiveFinetuningType(fields) !== 'lora') {
    return false;
  }
  if (fields.backend !== 'unsloth') {
    return true;
  }
  // Absent means the API default, which is `lora` — an unmerged adapter.
  const saveMethod = fields.unsloth?.output?.save_method;
  return saveMethod === undefined || saveMethod === 'lora';
};

type ModelFieldName = 'automodel.model' | 'unsloth.model.name' | 'rl.model';

/** Likewise for the base model reference. */
export const MODEL_FIELD_BY_BACKEND: Record<CustomizationBackend, ModelFieldName> = {
  automodel: 'automodel.model',
  unsloth: 'unsloth.model.name',
  rl: 'rl.model',
};

/**
 * The data each Automodel training type trains on. A partial type runs the same algorithm on the
 * same data as its base type, with only some modules trainable.
 */
const AUTOMODEL_DATA_TRAINING_TYPE: Record<AutomodelTrainingSpecTrainingType, TrainingType> = {
  sft: 'sft',
  distillation: 'distillation',
  partial_sft: 'sft',
  partial_distillation: 'distillation',
};

/** Unsloth is SFT-only; automodel and RL each carry their own method selector. */
export const resolveTrainingType = (
  backend: CustomizationBackend,
  automodelTrainingType: CustomizationFormFields['automodel']['training']['training_type'],
  rlTrainingType: GrpoFormFields['trainingType'] | undefined
): TrainingType => {
  switch (backend) {
    case 'rl':
      return rlTrainingType ?? 'dpo';
    case 'automodel':
      return AUTOMODEL_DATA_TRAINING_TYPE[automodelTrainingType ?? 'sft'];
    default:
      return 'sft';
  }
};

/**
 * Every default below comes from `specDefaults.ts`, which parses each backend's generated
 * Zod schema once and lets Zod apply the spec's `default:` values. A field the spec leaves
 * without a default arrives `undefined` — the form's signal to render it unset rather than
 * invent a starting value.
 */

/**
 * `rl.training` is shared by the DPO and GRPO forms, so each method's defaults must stand
 * alone: a GRPO value left in the DPO object would silently override the backend. Each
 * comes from its own arm of the discriminated union, so values that differ per method —
 * `ref_policy_kl_penalty` is 0.05 on DPO and 0 on GRPO — stay correct without restating.
 */
export const RL_DPO_TRAINING_DEFAULTS = RL_DPO_DEFAULT_SPEC.training;

const grpoTraining = RL_GRPO_DEFAULT_SPEC.training as RlGRPOTraining;

/**
 * Both arms come straight from the spec. The GRPO arm carries its own values for anything
 * the two methods differ on, so nothing needs restating here — and a field the spec leaves
 * without a default stays absent, which is how it reaches the form unset.
 */
export const RL_GRPO_TRAINING_DEFAULTS = RL_GRPO_DEFAULT_SPEC.training;

export const FORM_DEFAULTS: CustomizationFormFields = {
  backend: 'automodel',
  outputName: '',
  description: '',
  automodel: AUTOMODEL_DEFAULT_SPEC,
  unsloth: UNSLOTH_DEFAULT_SPEC,
  rl: RL_DPO_DEFAULT_SPEC,
  grpo: {
    /** 'grpo' shows the GRPO sections; 'dpo' shows DPO. Maps to training.type on submit. */
    trainingType: 'dpo',
    environmentFileset: '',
    ...grpoTraining,
  },
};

const automodelBodySpec = CustomizationCreateAutomodelJobBody.shape.spec;
const automodelSpecSchema = automodelBodySpec
  .omit({ output: true })
  .extend({
    model: z.string().min(1, 'Please select a model'),
    dataset: automodelBodySpec.shape.dataset.extend({
      training: z.string().min(1, 'Training dataset is required'),
    }),
  })
  .superRefine((spec, ctx) => {
    if (spec.training.training_type === 'distillation' && !spec.training.teacher_model) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        message: 'Teacher model is required for distillation',
        path: ['training', 'teacher_model'],
      });
    }
  });

const unslothBodySpec = CustomizationCreateUnslothJobBody.shape.spec;
const unslothSpecSchema = unslothBodySpec.omit({ output: true }).extend({
  model: unslothBodySpec.shape.model.extend({
    name: z.string().min(1, 'Please select a model'),
  }),
  dataset: unslothBodySpec.shape.dataset.extend({
    path: z.string().min(1, 'Training dataset is required'),
  }),
});

const rlBodySpec = CustomizationCreateRlJobBody.shape.spec;
const rlSpecSchema = rlBodySpec.omit({ output: true }).extend({
  model: z.string().min(1, 'Please select a model'),
  dataset: z.string().min(1, 'Training dataset is required'),
});

export const customizationFormSchema = z
  .object({
    backend: z.nativeEnum(CustomizationBackend),
    outputName: z.string().min(1, 'Output model name is required'),
    description: z.string(),
    automodel: z.unknown(),
    unsloth: z.unknown(),
    rl: z.unknown(),
    grpo: z.unknown(),
  })
  .superRefine((data, ctx) => {
    let spec: z.ZodTypeAny;
    let value: unknown;
    if (data.backend === 'automodel') {
      spec = automodelSpecSchema;
      value = data.automodel;
    } else if (data.backend === 'unsloth') {
      spec = unslothSpecSchema;
      value = data.unsloth;
    } else {
      spec = rlSpecSchema;
      value = data.rl;
      const grpo = data.grpo as Partial<GrpoFormFields> | undefined;
      // Mirrors the backend's _min_learning_rate_does_not_exceed_peak against the rate it
      // would resolve, since an unset peak hides the conflict until submit.
      const rlTraining = (data.rl as RlJobInput | undefined)?.training;
      const minLearningRate = rlTraining?.min_learning_rate;
      const peakLearningRate =
        rlTraining?.learning_rate ??
        learningRateDefault(
          grpo?.trainingType === 'grpo'
            ? { backend: 'rl', method: 'grpo', finetuningType: grpo.finetuning_type }
            : { backend: 'rl', method: 'dpo' }
        );
      if (
        minLearningRate != null &&
        peakLearningRate != null &&
        minLearningRate > peakLearningRate
      ) {
        ctx.addIssue({
          code: z.ZodIssueCode.custom,
          message: `Min learning rate cannot exceed the peak learning rate (${peakLearningRate})`,
          path: ['rl', 'training', 'min_learning_rate'],
        });
      }
      if (grpo?.trainingType === 'grpo') {
        if (!grpo.environmentFileset) {
          ctx.addIssue({
            code: z.ZodIssueCode.custom,
            message: 'A reward environment fileset is required for GRPO training',
            path: ['grpo', 'environmentFileset'],
          });
        }
        // Mirrors the backend's _generation_length_fits_context validator: max_seq_length
        // is the whole prompt + generation budget, so a larger generation cap is
        // unsatisfiable and the job is rejected at submit.
        const maxSeqLength = rlTraining?.max_seq_length;
        if (
          grpo.max_new_tokens != null &&
          maxSeqLength != null &&
          grpo.max_new_tokens > maxSeqLength
        ) {
          ctx.addIssue({
            code: z.ZodIssueCode.custom,
            message: `Max new tokens cannot exceed the max sequence length (${maxSeqLength}), which is the total prompt + generation budget`,
            path: ['grpo', 'max_new_tokens'],
          });
        }
        // Mirrors the backend's validate_for_training: a remainder otherwise surfaces
        // only as an assert at the first optimizer step, once the job holds GPUs.
        const batchSize = rlTraining?.batch_size;
        const generations = grpo.num_generations_per_prompt;
        // Omitting num_prompts_per_step does not skip the rule: the backend derives it,
        // and the floor division is the case its own comment flags as the failure.
        const prompts =
          grpo.num_prompts_per_step ??
          (batchSize != null && generations
            ? Math.max(Math.floor(batchSize / generations), 1)
            : null);
        const rolloutBatch = prompts != null && generations != null ? prompts * generations : null;
        if (
          rolloutBatch != null &&
          batchSize != null &&
          batchSize > 0 &&
          rolloutBatch % batchSize !== 0
        ) {
          ctx.addIssue({
            code: z.ZodIssueCode.custom,
            message: `Prompts per step × rollouts per prompt (${rolloutBatch}) must be a multiple of the global batch size (${batchSize})`,
            path: ['grpo', 'num_prompts_per_step'],
          });
        }
      }
    }
    const result = spec.safeParse(value);
    if (!result.success) {
      for (const issue of result.error.issues) {
        ctx.addIssue({ ...issue, path: [data.backend, ...issue.path] });
      }
    }
  });

/**
 * `deployment_config` on a job spec: the name of a `ModelDeploymentConfig` the job's
 * model_entity task resolves and deploys from once training finishes.
 *
 * Every builder below sets this **unconditionally**, including to `undefined`, rather
 * than spreading it in only when present. `jobToFormFields` clones a job by copying its
 * whole spec into the form (`automodel: stripNulls(job.spec)`, and the same for RL and
 * unsloth), so a cloned job arrives carrying whatever `deployment_config` it ran with.
 * A conditional spread leaves that value in place when the user opts out — the job then
 * deploys a model they declined to deploy.
 *
 * Assigning `undefined` is safe against `extra="forbid"`: `JSON.stringify` drops
 * undefined-valued keys, so the field is absent on the wire exactly as if it had never
 * been set, while still overriding the spread.
 */
export const formToAutomodelCreate = (
  f: CustomizationFormFields,
  deploymentConfig?: string
): AutomodelJobsJobRequest => {
  const { training } = f.automodel;
  const usesLora =
    training.finetuning_type === 'lora' || training.finetuning_type === 'lora_merged';
  const isDistillation = training.training_type === 'distillation';
  const spec: AutomodelJobInput = {
    ...f.automodel,
    integrations: cleanIntegrations(f.automodel.integrations),
    training: {
      ...training,
      // The backend merges when `finetuning_type` is lora_merged *or* `lora.merge` is
      // set, so the two say the same thing. The form only offers the first, and sends
      // the second to match rather than letting a cloned job's stale flag decide.
      lora: usesLora
        ? { ...training.lora, merge: training.finetuning_type === 'lora_merged' }
        : undefined,
      teacher_model: isDistillation ? training.teacher_model || undefined : undefined,
      teacher_precision: isDistillation ? training.teacher_precision : undefined,
      distillation_ratio: isDistillation ? training.distillation_ratio : undefined,
      distillation_temperature: isDistillation ? training.distillation_temperature : undefined,
      offload_teacher: isDistillation ? training.offload_teacher : undefined,
    },
    output: { name: f.outputName, description: f.description || undefined },
    deployment_config: deploymentConfig,
  };
  return {
    name: f.outputName || undefined,
    description: f.description || undefined,
    spec,
  };
};

/**
 * Blank text fields mean "no integration", not "an integration named empty string". Drop
 * empty values, then drop a provider whose fields are all empty, then the whole block.
 */
const cleanIntegrations = (
  integrations: IntegrationsSpec | undefined | null
): IntegrationsSpec | undefined => {
  if (!integrations) {
    return undefined;
  }
  const prune = <T extends object>(obj: T | undefined | null): T | undefined => {
    if (!obj) {
      return undefined;
    }
    const kept = Object.entries(obj).filter(([, v]) =>
      typeof v === 'string' ? v.trim() !== '' : Array.isArray(v) ? v.length > 0 : v != null
    );
    return kept.length > 0 ? (Object.fromEntries(kept) as T) : undefined;
  };
  const wandb = prune(integrations.wandb);
  const mlflow = prune(integrations.mlflow);
  return wandb || mlflow ? { ...(wandb && { wandb }), ...(mlflow && { mlflow }) } : undefined;
};

/**
 * react-hook-form materialises a parent object as soon as one of its nested controls
 * registers, so an untouched group arrives as `{}` (or all-undefined) rather than absent.
 * Sending that is not the same as sending nothing: the backend rejects a reward_shaping
 * with no penalty set, and would read an empty reward_scaling as an identity mapping the
 * user never asked for.
 */
const omitIfEmpty = <T extends object>(group: T | undefined | null): T | undefined => {
  if (!group) {
    return undefined;
  }
  const kept = Object.entries(group).filter(([, v]) => v != null);
  return kept.length > 0 ? (Object.fromEntries(kept) as T) : undefined;
};

/** An empty list is not a filter — send nothing so the backend keeps its own default. */
const emptyToUndefined = (v: string[] | undefined | null) => (v && v.length > 0 ? v : undefined);

export const formToRlCreate = (
  f: CustomizationFormFields,
  deploymentConfig?: string
): RlJobsJobRequest => {
  if (f.grpo.trainingType === 'grpo') {
    const t = f.rl.training;
    const isLora = f.grpo.finetuning_type === RlGRPOTrainingFinetuningType.lora;
    const spec: RlJobInput = {
      model: f.rl.model,
      dataset: f.rl.dataset,
      environment: f.grpo.environmentFileset || undefined,
      integrations: cleanIntegrations(f.rl.integrations),
      training: {
        type: 'grpo',
        optimizer_type: t.optimizer_type,
        learning_rate: t.learning_rate,
        min_learning_rate: t.min_learning_rate,
        weight_decay: t.weight_decay,
        adam_beta1: t.adam_beta1,
        adam_beta2: t.adam_beta2,
        adam_eps: t.adam_eps,
        warmup_steps: t.warmup_steps,
        max_steps: t.max_steps,
        val_check_interval: t.val_check_interval,
        val_at_end: t.val_at_end,
        keep_top_k: t.keep_top_k,
        batch_size: t.batch_size,
        micro_batch_size: t.micro_batch_size,
        activation_checkpointing: t.activation_checkpointing,
        max_seq_length: t.max_seq_length,
        seed: t.seed,
        parallelism: t.parallelism,
        max_grad_norm: t.max_grad_norm,
        finetuning_type: f.grpo.finetuning_type,
        lora: isLora
          ? {
              ...f.grpo.lora,
              target_modules: emptyToUndefined(f.grpo.lora?.target_modules),
              exclude_modules: emptyToUndefined(f.grpo.lora?.exclude_modules),
            }
          : undefined,
        num_generations_per_prompt: f.grpo.num_generations_per_prompt,
        num_prompts_per_step: f.grpo.num_prompts_per_step,
        overlong_filtering: f.grpo.overlong_filtering,
        temperature: f.grpo.temperature,
        max_new_tokens: f.grpo.max_new_tokens,
        val_at_start: f.grpo.val_at_start,
        normalize_rewards: f.grpo.normalize_rewards,
        max_rollout_turns: f.grpo.max_rollout_turns,
        ref_policy_kl_penalty: t.ref_policy_kl_penalty,
        ratio_clip_min: f.grpo.ratio_clip_min,
        ratio_clip_max: f.grpo.ratio_clip_max,
        epochs: t.epochs,
        execution_profile: t.execution_profile || undefined,
        ratio_clip_c: f.grpo.ratio_clip_c,
        advantage_clip_low: f.grpo.advantage_clip_low,
        advantage_clip_high: f.grpo.advantage_clip_high,
        use_dynamic_sampling: f.grpo.use_dynamic_sampling,
        // The backend rejects a multiplier other than 1.0 unless dynamic sampling is on,
        // so the two always travel together.
        batch_multiplier: f.grpo.use_dynamic_sampling ? f.grpo.batch_multiplier : undefined,
        dynamic_sampling_max_gen_batches: f.grpo.use_dynamic_sampling
          ? f.grpo.dynamic_sampling_max_gen_batches
          : undefined,
        use_leave_one_out_baseline: f.grpo.use_leave_one_out_baseline,
        use_importance_sampling_correction: f.grpo.use_importance_sampling_correction,
        use_on_policy_kl_approximation: f.grpo.use_on_policy_kl_approximation,
        truncated_importance_sampling_type: f.grpo.truncated_importance_sampling_type,
        truncated_importance_sampling_ratio: f.grpo.truncated_importance_sampling_ratio,
        truncated_importance_sampling_ratio_min: f.grpo.truncated_importance_sampling_ratio_min,
        reward_scaling: omitIfEmpty(f.grpo.reward_scaling),
        reward_shaping: omitIfEmpty(f.grpo.reward_shaping),
        policy_backend: f.grpo.policy_backend,
        batching_strategy: f.grpo.batching_strategy,
        sequence_length_round: f.grpo.sequence_length_round,
        top_k: f.grpo.top_k,
        train_mb_tokens: f.grpo.train_mb_tokens,
        router_aux_loss_coef: f.grpo.router_aux_loss_coef,
        vllm_tensor_parallel_size: f.grpo.vllm_tensor_parallel_size,
        vllm_gpu_memory_utilization: f.grpo.vllm_gpu_memory_utilization,
        hf_config_overrides: f.grpo.hf_config_overrides,
        automodel_kwargs: f.grpo.automodel_kwargs,
      },
      output: { name: f.outputName || undefined },
      deployment_config: deploymentConfig,
    };
    return {
      name: f.outputName || undefined,
      description: f.description || undefined,
      spec,
    };
  }

  // Explicitly pick the DPO-form-exposed fields rather than spreading, so a field the
  // GRPO form binds to can never leak into a DPO request. Every control rendered by
  // GeneralParametersSection's `rl` branch and DpoParametersSection must appear here —
  // anything omitted is a control the user can change that the request then ignores.
  const dpo = f.rl.training as RlDPOTraining;
  return {
    name: f.outputName || undefined,
    description: f.description || undefined,
    spec: {
      model: f.rl.model,
      dataset: f.rl.dataset,
      integrations: cleanIntegrations(f.rl.integrations),
      training: {
        type: 'dpo' as const,
        optimizer_type: dpo.optimizer_type,
        learning_rate: dpo.learning_rate,
        min_learning_rate: dpo.min_learning_rate,
        weight_decay: dpo.weight_decay,
        adam_beta1: dpo.adam_beta1,
        adam_beta2: dpo.adam_beta2,
        adam_eps: dpo.adam_eps,
        warmup_steps: dpo.warmup_steps,
        epochs: dpo.epochs,
        max_steps: dpo.max_steps,
        val_check_interval: dpo.val_check_interval,
        val_at_end: dpo.val_at_end,
        keep_top_k: dpo.keep_top_k,
        batch_size: dpo.batch_size,
        micro_batch_size: dpo.micro_batch_size,
        activation_checkpointing: dpo.activation_checkpointing,
        max_seq_length: dpo.max_seq_length,
        seed: dpo.seed,
        parallelism: dpo.parallelism,
        max_grad_norm: dpo.max_grad_norm,
        ref_policy_kl_penalty: dpo.ref_policy_kl_penalty,
        preference_loss_weight: dpo.preference_loss_weight,
        sft_loss_weight: dpo.sft_loss_weight,
        preference_average_log_probs: dpo.preference_average_log_probs,
        sft_average_log_probs: dpo.sft_average_log_probs,
        execution_profile: dpo.execution_profile || undefined,
      },
      output: { name: f.outputName || undefined },
      // Both arms of this builder take the same `deploymentConfig`. DPO is always
      // full-weight, so the form offers the output-model deployment for it and creates
      // the config -- dropping the name here left that config orphaned and the trained
      // model unserved.
      deployment_config: deploymentConfig,
    },
  };
};

export const formToUnslothCreate = (
  f: CustomizationFormFields,
  deploymentConfig?: string
): UnslothJobsJobRequest => {
  const { training } = f.unsloth;
  const usesLora = training?.finetuning_type === 'lora';
  return {
    name: f.outputName || undefined,
    description: f.description || undefined,
    spec: {
      ...f.unsloth,
      integrations: cleanIntegrations(f.unsloth.integrations),
      model: usesLora
        ? f.unsloth.model
        : { ...f.unsloth.model, load_in_4bit: false, load_in_8bit: false },
      hardware: { ...f.unsloth.hardware, gpus: f.unsloth.hardware?.gpus || undefined },
      training: training && { ...training, lora: usesLora ? training.lora : undefined },
      // `save_method` is carried through rather than dropped: `producesAdapter` reads it
      // to decide whether the output is an adapter, and a value the predicate honours but
      // the request discards would let Studio and the job disagree about what a run emits.
      output: {
        name: f.outputName || undefined,
        description: f.description || undefined,
        save_method: f.unsloth.output?.save_method,
      },
      // Unconditional, overriding the `...f.unsloth` spread above — see the note on
      // `formToAutomodelCreate`. Unsloth's is the one that can also carry an inline
      // `DeploymentParams` object rather than a config name, which a clone would
      // otherwise replay in full.
      deployment_config: deploymentConfig,
    },
  };
};

/** Null means "unset" in API responses and skill templates; the generated schemas want absent. */
export const stripNulls = <T>(value: T): T => {
  if (value === null) {
    return undefined as unknown as T;
  }
  if (Array.isArray(value)) {
    return value.map(stripNulls) as unknown as T;
  }
  if (typeof value === 'object') {
    return Object.fromEntries(
      Object.entries(value as Record<string, unknown>).map(([k, v]) => [k, stripNulls(v)])
    ) as T;
  }
  return value;
};

/** What the form replays. A saved template carries the same spec under `config`. */
export interface ReplayableJob {
  /** A job's spec as stored, or one about to be submitted. */
  spec: CustomizationJob['spec'] | AutomodelJobInput | UnslothJobInput | RlJobInput;
  description?: string | null;
  /**
   * Which arm to replay into. A job has to be inferred from its spec, but a saved template
   * persists this — and inference would drop a valid config that omits the optional field
   * it keys on, e.g. an automodel config with no `parallelism`.
   */
  backend?: CustomizationBackend;
}

/** `value` restricted to the keys `known` also has, so nothing is added, only dropped. */
const keepKnownKeys = (value: unknown, known: unknown): unknown => {
  if (Array.isArray(value) && Array.isArray(known)) {
    return value.map((item, i) => keepKnownKeys(item, known[i]));
  }
  if (!isPlainObject(value) || !isPlainObject(known)) {
    return value;
  }
  return Object.fromEntries(
    Object.entries(value)
      .filter(([key]) => key in known)
      .map(([key, v]) => [key, keepKnownKeys(v, known[key])])
  );
};

const unwrapSchema = (schema: z.ZodTypeAny): z.ZodTypeAny => {
  if (schema instanceof z.ZodOptional || schema instanceof z.ZodNullable) {
    return unwrapSchema(schema.unwrap());
  }
  if (schema instanceof z.ZodDefault) {
    return unwrapSchema(schema.removeDefault());
  }
  return schema;
};

/** The union arm whose literal fields (e.g. RL's `training.type`) all match `value`. */
const matchingUnionOption = (
  union: z.ZodUnion<z.ZodUnionOptions>,
  value: Record<string, unknown>
): z.AnyZodObject | undefined =>
  union.options
    .map(unwrapSchema)
    .filter((option): option is z.AnyZodObject => option instanceof z.ZodObject)
    .find((option) =>
      Object.entries(option.shape as z.ZodRawShape).every(([key, field]) => {
        const inner = unwrapSchema(field);
        return !(inner instanceof z.ZodLiteral) || !(key in value) || value[key] === inner.value;
      })
    );

/**
 * `keepKnownKeys` against the schema itself, for a spec that fails to parse. A union with no
 * arm that matches is left as it is rather than guessed at.
 */
const keepSchemaKeys = (value: unknown, schema: z.ZodTypeAny): unknown => {
  const inner = unwrapSchema(schema);
  if (Array.isArray(value)) {
    return inner instanceof z.ZodArray
      ? value.map((item) => keepSchemaKeys(item, inner.element))
      : value;
  }
  if (!isPlainObject(value)) {
    return value;
  }
  const object = inner instanceof z.ZodUnion ? matchingUnionOption(inner, value) : inner;
  if (!(object instanceof z.ZodObject)) {
    return value;
  }
  const shape = object.shape as z.ZodRawShape;
  return Object.fromEntries(
    Object.entries(value)
      .filter(([key]) => key in shape)
      .map(([key, v]) => [key, keepSchemaKeys(v, shape[key])])
  );
};

/**
 * A stored spec is the backend's output shape, which has fields its submit forbids (e.g.
 * `backend`). The generated schemas aren't strict, so parsing drops them at every level, but
 * it also fills defaults, and the backend treats an unset field differently from one at its
 * default. So the parse only says which keys to keep. A spec that fails to parse is walked
 * against the schema instead, and the form reports what made it fail.
 */
const toSubmittableSpec = <T>(schema: z.AnyZodObject, spec: unknown): T => {
  const cleaned = stripNulls(spec) as Record<string, unknown>;
  const parsed = schema.safeParse(cleaned);
  if (parsed.success) {
    return keepKnownKeys(cleaned, parsed.data) as T;
  }
  return keepSchemaKeys(cleaned, schema) as T;
};

export const jobToFormFields = (job: ReplayableJob): CustomizationFormFields => {
  const backend = job.backend ?? getCustomizationBackend(job.spec);

  if (backend === CustomizationBackend.automodel) {
    const spec = withoutDefaultLearningRate(
      backend,
      toSubmittableSpec<AutomodelJobInput>(automodelBodySpec, job.spec)
    );
    // A job submitted outside Studio can ask to merge either way round. Both merge, and
    // the form only shows `finetuning_type`, so a job carrying `lora.merge` has to come
    // back as lora_merged or it would replay as an unmerged adapter.
    const merges = spec.training?.lora?.merge === true;
    return {
      ...FORM_DEFAULTS,
      outputName: generateDefaultName(),
      description: job.description ?? '',
      backend: 'automodel',
      automodel:
        merges && spec.training.finetuning_type === 'lora'
          ? { ...spec, training: { ...spec.training, finetuning_type: 'lora_merged' } }
          : spec,
    };
  }
  if (backend === CustomizationBackend.rl) {
    const spec = withoutDefaultLearningRate(
      backend,
      toSubmittableSpec<RlJobInput>(rlBodySpec, job.spec)
    );
    // GRPO-only hyperparameters live in the `grpo` namespace, not on spec.training,
    // so replaying the spec alone would present a cloned GRPO job as a default DPO one.
    const grpo = spec.training.type === 'grpo' ? spec.training : undefined;
    const defaults = FORM_DEFAULTS.grpo;
    return {
      ...FORM_DEFAULTS,
      outputName: generateDefaultName(),
      description: job.description ?? '',
      backend: 'rl',
      rl: spec,
      grpo: {
        ...defaults,
        trainingType: grpo ? 'grpo' : 'dpo',
        environmentFileset: spec.environment ?? '',
        ...(grpo && {
          num_generations_per_prompt:
            grpo.num_generations_per_prompt ?? defaults.num_generations_per_prompt,
          num_prompts_per_step: grpo.num_prompts_per_step ?? defaults.num_prompts_per_step,
          overlong_filtering: grpo.overlong_filtering ?? defaults.overlong_filtering,
          max_rollout_turns: grpo.max_rollout_turns ?? defaults.max_rollout_turns,
          normalize_rewards: grpo.normalize_rewards ?? defaults.normalize_rewards,
          ratio_clip_min: grpo.ratio_clip_min ?? defaults.ratio_clip_min,
          ratio_clip_max: grpo.ratio_clip_max ?? defaults.ratio_clip_max,
          temperature: grpo.temperature ?? defaults.temperature,
          val_at_start: grpo.val_at_start ?? defaults.val_at_start,
          max_new_tokens: grpo.max_new_tokens ?? defaults.max_new_tokens,
          finetuning_type: grpo.finetuning_type ?? defaults.finetuning_type,
          lora: grpo.lora ? { ...defaults.lora, ...grpo.lora } : defaults.lora,
          use_dynamic_sampling: grpo.use_dynamic_sampling ?? defaults.use_dynamic_sampling,
          batch_multiplier: grpo.batch_multiplier ?? defaults.batch_multiplier,
          dynamic_sampling_max_gen_batches:
            grpo.dynamic_sampling_max_gen_batches ?? defaults.dynamic_sampling_max_gen_batches,
          use_leave_one_out_baseline:
            grpo.use_leave_one_out_baseline ?? defaults.use_leave_one_out_baseline,
          use_importance_sampling_correction:
            grpo.use_importance_sampling_correction ?? defaults.use_importance_sampling_correction,
          use_on_policy_kl_approximation:
            grpo.use_on_policy_kl_approximation ?? defaults.use_on_policy_kl_approximation,
          policy_backend: grpo.policy_backend ?? defaults.policy_backend,
          batching_strategy: grpo.batching_strategy ?? defaults.batching_strategy,
          sequence_length_round: grpo.sequence_length_round ?? defaults.sequence_length_round,
          vllm_gpu_memory_utilization:
            grpo.vllm_gpu_memory_utilization ?? defaults.vllm_gpu_memory_utilization,
          // No `??` fallback: these are unset by default, and absence is meaningful.
          ratio_clip_c: grpo.ratio_clip_c,
          advantage_clip_low: grpo.advantage_clip_low,
          advantage_clip_high: grpo.advantage_clip_high,
          truncated_importance_sampling_type: grpo.truncated_importance_sampling_type,
          truncated_importance_sampling_ratio: grpo.truncated_importance_sampling_ratio,
          truncated_importance_sampling_ratio_min: grpo.truncated_importance_sampling_ratio_min,
          top_k: grpo.top_k,
          train_mb_tokens: grpo.train_mb_tokens,
          router_aux_loss_coef: grpo.router_aux_loss_coef,
          vllm_tensor_parallel_size: grpo.vllm_tensor_parallel_size,
          reward_scaling: grpo.reward_scaling,
          reward_shaping: grpo.reward_shaping,
          hf_config_overrides: grpo.hf_config_overrides,
          automodel_kwargs: grpo.automodel_kwargs,
        }),
      },
    };
  }
  return {
    ...FORM_DEFAULTS,
    outputName: generateDefaultName(),
    description: job.description ?? '',
    backend: 'unsloth',
    unsloth: withoutDefaultLearningRate(
      CustomizationBackend.unsloth,
      toSubmittableSpec<UnslothJobInput>(unslothBodySpec, job.spec)
    ),
  };
};

/**
 * Form values for a route entered with state: either a template supplying `initialValues`
 * outright, or a job to clone.
 */
export const getInitialFormValuesFromState = (
  state: unknown
): CustomizationFormFields | undefined => {
  if (typeof state !== 'object' || state === null) {
    return undefined;
  }
  const { initialValues, cloneFromJob } = state as {
    initialValues?: unknown;
    cloneFromJob?: unknown;
  };

  if (customizationFormSchema.safeParse(initialValues).success) {
    return initialValues as CustomizationFormFields;
  }

  if (typeof cloneFromJob === 'object' && cloneFromJob !== null) {
    const spec = (cloneFromJob as Record<string, unknown>).spec;
    if (isAutomodelSpec(spec) || isUnslothSpec(spec) || isRlSpec(spec)) {
      return jobToFormFields(cloneFromJob as CustomizationJob);
    }
  }

  return undefined;
};

/**
 * Null when the template names a backend the form has no arm for: `jobToFormFields` falls
 * back to a default form, which would present it as the wrong backend rather than refuse it.
 */
export const templateToFormFields = (
  template: Pick<CustomizationJobTemplate, 'backend' | 'config' | 'description'>
): CustomizationFormFields | null => {
  const backend = toCustomizationBackend(template.backend);
  if (!backend) {
    return null;
  }
  return jobToFormFields({
    spec: template.config as unknown as CustomizationJob['spec'],
    description: template.description,
    backend,
  });
};
