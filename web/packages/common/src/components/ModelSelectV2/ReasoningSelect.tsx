// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { TextInputSpinner } from '@nemo/common/src/components/form/TextInputSpinner';
import type { ModelReasoning } from '@nemo/sdk/generated/platform/schema';
import { FormField, Select } from '@nvidia/foundations-react-core';
import type { FC } from 'react';

/** The inference gateway's unified `reasoning` request field. */
export interface ReasoningSetting {
  enabled?: boolean;
  effort?: string;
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
  return 'on';
};

const toOption = (label: string, setting?: ReasoningSetting): ReasoningOption => ({
  value: settingKey(setting),
  label,
  setting,
});

export const reasoningOptions = (controls: ModelReasoning): ReasoningOption[] => {
  const efforts = [
    ...new Set([...(controls.effort_levels ?? []), ...Object.keys(controls.effort_flags ?? {})]),
  ].filter((effort) => effort !== OFF_EFFORT);

  const options = [toOption('Model default')];
  if (!controls.always_on) {
    options.push(toOption('Off', { enabled: false }));
    if (!efforts.length) {
      options.push(toOption('On', { enabled: true }));
    }
  }
  return [...options, ...efforts.map((effort) => toOption(effort, { effort }))];
};

const helpText = (controls: ModelReasoning | undefined, options: ReasoningOption[]) => {
  if (!controls) {
    return 'This model has no known reasoning settings.';
  }
  if (options.length === 1) {
    return 'This model always reasons and has no effort setting.';
  }
  return undefined;
};

export const ReasoningSelect: FC<ReasoningSelectProps> = ({
  controls,
  loading = false,
  value,
  onChange,
  disabled = false,
}) => {
  const options = controls ? reasoningOptions(controls) : [toOption('Model default')];
  const help = loading ? undefined : helpText(controls, options);

  return (
    <FormField
      slotLabel="Reasoning"
      slotInfo="Turns the model's reasoning on or off, or sets its effort. Model default sends nothing."
      slotHelp={help}
    >
      <Select
        size="small"
        items={options.map((option) => ({ value: option.value, children: option.label }))}
        value={settingKey(value)}
        onValueChange={(next) => onChange(options.find((option) => option.value === next)?.setting)}
        disabled={disabled || loading || options.length === 1}
        slotEnd={loading ? <TextInputSpinner /> : undefined}
      />
    </FormField>
  );
};
