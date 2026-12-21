// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type {
  ReasoningChoices,
  ReasoningOption,
  ReasoningSetting,
} from '@nemo/common/src/components/ReasoningSelect/types';
import type { ModelReasoning, ReasoningBudget } from '@nemo/sdk/generated/platform/schema';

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
  if (!setting || maxTokens === undefined || settingKey(setting) === OFF_KEY) {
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

const onLevels = (controls: ModelReasoning): string[] =>
  (controls.effort_levels ?? []).filter((level) => level !== OFF_EFFORT);

// The gateway passes any effort through to a provider that validates it and lists none.
const acceptsAnyEffort = (controls: ModelReasoning): boolean =>
  Boolean(controls.upstream_validates) && !effortsOf(controls).length;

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

// Without a switch the gateway turns reasoning on with a default effort.
const canTurnOn = (controls: ModelReasoning): boolean =>
  Boolean(controls.always_on) ||
  hasSwitch(controls) ||
  onLevels(controls).length > 0 ||
  Boolean(controls.upstream_validates);

const sharedEfforts = (all: readonly ModelReasoning[]): string[] => {
  const listed = all.filter((controls) => !acceptsAnyEffort(controls)).map(effortsOf);
  if (!listed.length) {
    return [];
  }
  const [first, ...rest] = listed;
  return first.filter(
    (effort) => effort !== OFF_EFFORT && rest.every((efforts) => efforts.includes(effort))
  );
};

/** What a request may ask for when it can reach any of the models; unknown if any model's controls are. */
export const reasoningChoices = (
  controlsPerModel: readonly (ModelReasoning | null | undefined)[]
): ReasoningChoices | undefined => {
  if (!controlsPerModel.length || controlsPerModel.some((controls) => !controls)) {
    return undefined;
  }
  const all = controlsPerModel as readonly ModelReasoning[];
  const budgets = all.map((controls) => controls.budget);
  const budget = budgets.every((each) => each)
    ? sharedBudget(budgets as ReasoningBudget[])
    : undefined;
  return {
    efforts: sharedEfforts(all),
    canTurnOff: all.every(canTurnOff),
    canTurnOn: all.every(canTurnOn) && !all.every((controls) => controls.always_on),
    ...(budget ? { budget } : {}),
  };
};

/** Keeps the budget below max_tokens so an answer fits, or drops it when nothing fits above its minimum. */
export const budgetBelowMaxTokens = (
  choices: ReasoningChoices | undefined,
  maxTokens: number
): ReasoningChoices | undefined => {
  if (!choices?.budget) {
    return choices;
  }
  const { budget, ...rest } = choices;
  const maximum = Math.min(budget.maximum ?? Number.POSITIVE_INFINITY, maxTokens - 1);
  if (maximum < (budget.minimum ?? 1)) {
    return rest;
  }
  return { ...rest, budget: { ...budget, maximum } };
};

export const clampBudget = (tokens: number, budget: ReasoningBudget): number =>
  Math.min(Math.max(tokens, budget.minimum ?? 1), budget.maximum ?? Number.POSITIVE_INFINITY);

/** Keeps a budget between the model's minimum and max_tokens, or drops it when nothing fits. */
export const capReasoningBudget = (
  setting: ReasoningSetting | undefined,
  maxTokens: number,
  budgetMinimum = 1
): ReasoningSetting | undefined => {
  if (setting?.max_tokens === undefined) {
    return setting;
  }
  if (maxTokens - 1 < budgetMinimum) {
    return withoutBudget(setting);
  }
  const max_tokens = Math.min(Math.max(setting.max_tokens, budgetMinimum), maxTokens - 1);
  if (max_tokens === setting.max_tokens) {
    return setting;
  }
  return { ...setting, max_tokens };
};

export const toOption = (label: string, setting?: ReasoningSetting): ReasoningOption => ({
  value: settingKey(setting),
  label,
  setting,
});

export const reasoningOptions = (choices: ReasoningChoices): ReasoningOption[] => {
  const options = [toOption('Model default')];
  if (choices.canTurnOff) {
    options.push(toOption('Off', { enabled: false }));
  }
  if (!choices.efforts.length && choices.canTurnOn) {
    options.push(toOption('On', { enabled: true }));
  }
  return [...options, ...choices.efforts.map((effort) => toOption(effort, { effort }))];
};

/** The chosen setting if the choices still offer it, with its budget kept in range. */
export const offeredReasoning = (
  setting: ReasoningSetting | undefined,
  choices: ReasoningChoices | undefined
): ReasoningSetting | undefined => {
  if (!setting || !choices) {
    return undefined;
  }
  const key = settingKey(setting);
  if (!reasoningOptions(choices).some((option) => option.value === key)) {
    return undefined;
  }
  if (setting.max_tokens === undefined) {
    return setting;
  }
  if (!choices.budget) {
    return withoutBudget(setting);
  }
  const max_tokens = clampBudget(setting.max_tokens, choices.budget);
  if (max_tokens === setting.max_tokens) {
    return setting;
  }
  return { ...setting, max_tokens };
};
