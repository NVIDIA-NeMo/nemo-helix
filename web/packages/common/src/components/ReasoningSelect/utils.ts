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

const hasSwitch = (controls: ModelReasoning): boolean =>
  Boolean(controls.thinking_toggle ?? controls.system_prompt_switch);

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
