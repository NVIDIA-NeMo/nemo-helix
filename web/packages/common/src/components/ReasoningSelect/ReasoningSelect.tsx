// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { TextInputSpinner } from '@nemo/common/src/components/form/TextInputSpinner';
import { FieldLabel } from '@nemo/common/src/components/ReasoningSelect/FieldLabel';
import { ReasoningBudgetInput } from '@nemo/common/src/components/ReasoningSelect/ReasoningBudgetInput';
import type { ReasoningSelectProps } from '@nemo/common/src/components/ReasoningSelect/types';
import {
  OFF_KEY,
  reasoningOptions,
  settingKey,
  toOption,
  withBudget,
} from '@nemo/common/src/components/ReasoningSelect/utils';
import { FormField, Select, Stack } from '@nvidia/foundations-react-core';
import type { FC } from 'react';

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
  if (!showSelect && !budget) {
    return null;
  }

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
        {budget && selected !== OFF_KEY ? (
          <ReasoningBudgetInput
            budget={budget}
            value={value}
            onChange={onChange}
            disabled={disabled || loading}
          />
        ) : null}
      </Stack>
    </FormField>
  );
};
