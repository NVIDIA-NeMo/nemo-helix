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

const sharedBudget = (budgets: ReasoningBudget[]): ReasoningBudget | undefined => {
  const minimums = budgets.map((budget) => budget.minimum ?? Number.NEGATIVE_INFINITY);
  const maximums = budgets.map((budget) => budget.maximum ?? Number.POSITIVE_INFINITY);
  const minimum = Math.max(...minimums);
  const maximum = Math.min(...maximums);
  if (minimum > maximum) {
    return undefined;
  }
  return {
    field: budgets[0].field,
    ...(Number.isFinite(minimum) ? { minimum } : {}),
    ...(Number.isFinite(maximum) ? { maximum } : {}),
  };
};

const effortsOf = (controls: ModelReasoning): string[] => [
  ...new Set([...(controls.effort_levels ?? []), ...Object.keys(controls.effort_flags ?? {})]),
];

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
  const restEfforts = rest.map(effortsOf);
  const budgets = all.map((controls) => controls.budget);
  const shared: ModelReasoning = {
    effort_levels: effortsOf(first).filter((effort) =>
      restEfforts.every((efforts) => efforts.includes(effort))
    ),
    always_on: all.some((controls) => controls.always_on),
    upstream_validates: all.every((controls) => controls.upstream_validates),
  };
  if (all.every(hasSwitch)) {
    shared.thinking_toggle = first.thinking_toggle;
    shared.system_prompt_switch = first.system_prompt_switch;
  }
  const budget = budgets.every((each) => each)
    ? sharedBudget(budgets as ReasoningBudget[])
    : undefined;
  if (budget) {
    shared.budget = budget;
  }
  return shared;
};

/**
 * The model's reasoning controls with the budget held below max_tokens, so an answer still fits.
 * The budget is left out when no value fits between its minimum and max_tokens.
 */
export const budgetBelowMaxTokens = (
  controls: ModelReasoning | undefined,
  maxTokens: number
): ModelReasoning | undefined => {
  if (!controls?.budget) {
    return controls;
  }
  const { budget, ...rest } = controls;
  const maximum = Math.min(budget.maximum ?? Number.POSITIVE_INFINITY, maxTokens - 1);
  if (maximum < (budget.minimum ?? 1)) {
    return rest;
  }
  return { ...rest, budget: { ...budget, maximum } };
};

/**
 * The setting with its reasoning budget lowered below max_tokens, for a budget set before
 * max_tokens dropped. The budget is dropped when that would put it under the model's minimum.
 */
export const capReasoningBudget = (
  setting: ReasoningSetting | undefined,
  maxTokens: number,
  budgetMinimum = 1
): ReasoningSetting | undefined => {
  if (setting?.max_tokens === undefined || setting.max_tokens < maxTokens) {
    return setting;
  }
  if (maxTokens - 1 < budgetMinimum) {
    return withoutBudget(setting);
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
