// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type {
  ReasoningBudget,
  ReasoningOption,
  ReasoningSetting,
} from '@nemo/common/src/components/ReasoningSelect/types';
import type { ModelReasoning } from '@nemo/sdk/generated/platform/schema';

const OFF_EFFORT = 'none';
const MODEL_DEFAULT = 'default';
export const OFF_KEY = 'off';

export const settingKey = (setting?: ReasoningSetting): string => {
  if (!setting) {
    return MODEL_DEFAULT;
  }
  if (setting.enabled === false || setting.effort === OFF_EFFORT) {
    return OFF_KEY;
  }
  if (setting.effort) {
    return `effort:${setting.effort}`;
  }
  if (setting.enabled) {
    return 'on';
  }
  return MODEL_DEFAULT;
};

export const withBudget = (
  setting: ReasoningSetting | undefined,
  maxTokens: number | undefined
): ReasoningSetting | undefined => {
  if (maxTokens === undefined || settingKey(setting) === OFF_KEY) {
    return setting;
  }
  return { ...setting, max_tokens: maxTokens };
};

export const withoutBudget = (
  setting: ReasoningSetting | undefined
): ReasoningSetting | undefined => {
  if (setting?.enabled === undefined && setting?.effort === undefined) {
    return undefined;
  }
  const kept: ReasoningSetting = {};
  if (setting.enabled !== undefined) {
    kept.enabled = setting.enabled;
  }
  if (setting.effort !== undefined) {
    kept.effort = setting.effort;
  }
  return kept;
};

const hasSwitch = (controls: ModelReasoning): boolean =>
  Boolean(controls.thinking_toggle ?? controls.system_prompt_switch);

const sharedBudget = (budgets: ReasoningBudget[]): ReasoningBudget => {
  const minimums = budgets.map((budget) => budget.minimum ?? Number.NEGATIVE_INFINITY);
  const maximums = budgets.map((budget) => budget.maximum ?? Number.POSITIVE_INFINITY);
  const minimum = Math.max(...minimums);
  const maximum = Math.min(...maximums);
  return {
    field: budgets[0].field,
    ...(Number.isFinite(minimum) ? { minimum } : {}),
    ...(Number.isFinite(maximum) ? { maximum } : {}),
  };
};

/**
 * Reasoning controls every one of the models accepts, for a request that may reach any of them.
 * Unknown when any model's controls are unknown.
 */
export const sharedReasoningControls = (
  controlsPerModel: readonly (ModelReasoning | undefined)[]
): ModelReasoning | undefined => {
  if (!controlsPerModel.length || controlsPerModel.some((controls) => !controls)) {
    return undefined;
  }
  const all = controlsPerModel as readonly ModelReasoning[];
  if (all.length === 1) {
    return all[0];
  }
  const [first, ...rest] = all;
  const effortLevels = (first.effort_levels ?? []).filter((level) =>
    rest.every((controls) => controls.effort_levels?.includes(level))
  );
  const effortFlags = Object.fromEntries(
    Object.entries(first.effort_flags ?? {}).filter(([effort]) =>
      rest.every((controls) => effort in (controls.effort_flags ?? {}))
    )
  );
  const budgets = all.map((controls) => controls.budget);
  const shared: ModelReasoning = {
    effort_levels: effortLevels,
    effort_flags: effortFlags,
    always_on: all.every((controls) => controls.always_on),
    upstream_validates: all.every((controls) => controls.upstream_validates),
  };
  if (all.every(hasSwitch)) {
    shared.thinking_toggle = first.thinking_toggle;
    shared.system_prompt_switch = first.system_prompt_switch;
  }
  if (budgets.every((budget) => budget)) {
    shared.budget = sharedBudget(budgets as ReasoningBudget[]);
  }
  return shared;
};

/** The model's reasoning controls with the budget held below max_tokens, so an answer still fits. */
export const budgetBelowMaxTokens = (
  controls: ModelReasoning | undefined,
  maxTokens: number
): ModelReasoning | undefined => {
  if (!controls?.budget) {
    return controls;
  }
  const maximum = Math.min(controls.budget.maximum ?? Number.POSITIVE_INFINITY, maxTokens - 1);
  return { ...controls, budget: { ...controls.budget, maximum } };
};

/** The setting with its reasoning budget lowered below max_tokens, for a budget set before max_tokens dropped. */
export const capReasoningBudget = (
  setting: ReasoningSetting | undefined,
  maxTokens: number
): ReasoningSetting | undefined => {
  if (setting?.max_tokens === undefined || setting.max_tokens < maxTokens) {
    return setting;
  }
  return { ...setting, max_tokens: maxTokens - 1 };
};

export const clampBudget = (tokens: number, budget: ReasoningBudget): number =>
  Math.min(Math.max(tokens, budget.minimum ?? 1), budget.maximum ?? Number.POSITIVE_INFINITY);

export const toOption = (label: string, setting?: ReasoningSetting): ReasoningOption => ({
  value: settingKey(setting),
  label,
  setting,
});

const canTurnOff = (controls: ModelReasoning): boolean => {
  if (controls.always_on) {
    return false;
  }
  const levels = controls.effort_levels ?? [];
  if (levels.includes(OFF_EFFORT) || hasSwitch(controls)) {
    return true;
  }
  return Boolean(controls.upstream_validates) && !levels.length;
};

export const reasoningOptions = (controls: ModelReasoning): ReasoningOption[] => {
  const efforts = [
    ...new Set([...(controls.effort_levels ?? []), ...Object.keys(controls.effort_flags ?? {})]),
  ].filter((effort) => effort !== OFF_EFFORT);

  const options = [toOption('Model default')];
  if (canTurnOff(controls)) {
    options.push(toOption('Off', { enabled: false }));
  }
  if (!efforts.length && !controls.always_on && hasSwitch(controls)) {
    options.push(toOption('On', { enabled: true }));
  }
  return [...options, ...efforts.map((effort) => toOption(effort, { effort }))];
};
