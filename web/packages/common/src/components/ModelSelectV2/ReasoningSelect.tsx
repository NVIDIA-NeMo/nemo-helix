// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { TextInputSpinner } from '@nemo/common/src/components/form/TextInputSpinner';
import { InfoCircle } from '@nemo/icons/icons';
import type { ModelReasoning } from '@nemo/sdk/generated/platform/schema';
import {
  Flex,
  FormField,
  Select,
  Stack,
  Text,
  TextInput,
  Tooltip,
} from '@nvidia/foundations-react-core';
import type { FC, ReactNode } from 'react';

/** The inference gateway's unified `reasoning` request field. */
export interface ReasoningSetting {
  enabled?: boolean;
  effort?: string;
  max_tokens?: number;
}

export interface ReasoningSelectProps {
  /** The selected model's reasoning controls; absent when the model has none known. */
  controls?: ModelReasoning;
  loading?: boolean;
  value?: ReasoningSetting;
  onChange: (value: ReasoningSetting | undefined) => void;
  disabled?: boolean;
}

export interface ReasoningOption {
  value: string;
  label: string;
  setting?: ReasoningSetting;
}

const OFF_EFFORT = 'none';
const MODEL_DEFAULT = 'default';

const settingKey = (setting?: ReasoningSetting): string => {
  if (!setting) {
    return MODEL_DEFAULT;
  }
  if (setting.enabled === false || setting.effort === OFF_EFFORT) {
    return 'off';
  }
  if (setting.effort) {
    return `effort:${setting.effort}`;
  }
  if (setting.enabled) {
    return 'on';
  }
  return MODEL_DEFAULT;
};

const withBudget = (
  setting: ReasoningSetting | undefined,
  maxTokens: number | undefined
): ReasoningSetting | undefined => {
  if (maxTokens === undefined || settingKey(setting) === 'off') {
    return setting;
  }
  return { ...setting, max_tokens: maxTokens };
};

const withoutBudget = (setting: ReasoningSetting | undefined): ReasoningSetting | undefined => {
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

const clampBudget = (tokens: number, budget: NonNullable<ModelReasoning['budget']>): number =>
  Math.min(Math.max(tokens, budget.minimum ?? 1), budget.maximum ?? tokens);

const FieldLabel: FC<{ label: string; info: ReactNode }> = ({ label, info }) => (
  <Flex direction="row" align="center" gap="density-xs">
    <Text kind="label/bold/sm">{label}</Text>
    <Tooltip slotContent={info} side="top">
      <InfoCircle size="12" className="shrink-0" />
    </Tooltip>
  </Flex>
);

const toOption = (label: string, setting?: ReasoningSetting): ReasoningOption => ({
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

export const ReasoningSelect: FC<ReasoningSelectProps> = ({
  controls,
  loading = false,
  value,
  onChange,
  disabled = false,
}) => {
  const options = controls ? reasoningOptions(controls) : [toOption('Model default')];
  const selected = settingKey(value);
  const showSelect = loading || options.length > 1;
  const budget = controls?.budget;
  const showBudget = Boolean(budget) && selected !== 'off';
  if (!showSelect && !showBudget) {
    return null;
  }

  const setBudget = (text: string) => {
    const tokens = Number.parseInt(text, 10);
    if (Number.isNaN(tokens)) {
      onChange(withoutBudget(value));
      return;
    }
    onChange({ ...value, max_tokens: tokens });
  };

  const clampTypedBudget = () => {
    if (budget && value?.max_tokens !== undefined) {
      onChange({ ...value, max_tokens: clampBudget(value.max_tokens, budget) });
    }
  };

  return (
    <FormField className="w-full">
      <Stack gap="4" className="w-full">
        {showSelect ? (
          <Stack gap="density-xs">
            <FieldLabel
              label="Reasoning"
              info="Turns the model's reasoning on or off, or sets its effort. Model default sends nothing."
            />
            <Select
              aria-label="Reasoning"
              size="small"
              items={options.map((option) => ({ value: option.value, children: option.label }))}
              value={selected}
              onValueChange={(next) =>
                onChange(
                  withBudget(
                    options.find((option) => option.value === next)?.setting,
                    value?.max_tokens
                  )
                )
              }
              disabled={disabled || loading}
              slotEnd={loading ? <TextInputSpinner /> : undefined}
            />
          </Stack>
        ) : null}
        {showBudget ? (
          <Stack gap="density-xs">
            <FieldLabel
              label="Max Reasoning Tokens"
              info="Caps the tokens the model spends reasoning, and turns reasoning on. Leave empty for the model's default."
            />
            <TextInput
              type="number"
              size="small"
              placeholder="Model default"
              min={budget?.minimum?.toString() ?? '1'}
              max={budget?.maximum?.toString()}
              value={value?.max_tokens?.toString() ?? ''}
              onValueChange={setBudget}
              onBlur={clampTypedBudget}
              disabled={disabled || loading}
              attributes={{ Input: { 'aria-label': 'Max Reasoning Tokens' } }}
            />
          </Stack>
        ) : null}
      </Stack>
    </FormField>
  );
};
