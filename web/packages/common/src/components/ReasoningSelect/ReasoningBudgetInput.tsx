// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { FieldLabel } from '@nemo/common/src/components/ReasoningSelect/FieldLabel';
import type { ReasoningSetting } from '@nemo/common/src/components/ReasoningSelect/types';
import { clampBudget, withoutBudget } from '@nemo/common/src/components/ReasoningSelect/utils';
import type { ReasoningBudget } from '@nemo/sdk/generated/platform/schema';
import { NumberInput, Stack } from '@nvidia/foundations-react-core';
import type { FC } from 'react';

interface ReasoningBudgetInputProps {
  budget: ReasoningBudget;
  value?: ReasoningSetting;
  onChange: (value: ReasoningSetting | undefined) => void;
  disabled: boolean;
}

export const ReasoningBudgetInput: FC<ReasoningBudgetInputProps> = ({
  budget,
  value,
  onChange,
  disabled,
}) => {
  const setBudget = (text: string) => {
    const tokens = Number.parseInt(text, 10);
    if (Number.isNaN(tokens)) {
      onChange(withoutBudget(value));
      return;
    }
    onChange({ ...value, max_tokens: tokens });
  };

  const clampTypedBudget = () => {
    if (value?.max_tokens !== undefined) {
      onChange({ ...value, max_tokens: clampBudget(value.max_tokens, budget) });
    }
  };

  const shown =
    value?.max_tokens === undefined
      ? undefined
      : Math.min(value.max_tokens, budget.maximum ?? Number.POSITIVE_INFINITY);

  return (
    <Stack gap="density-xs">
      <FieldLabel
        label="Max Reasoning Tokens"
        info="Caps the tokens the model spends reasoning, and turns reasoning on. Leave empty for the model's default."
      />
      <NumberInput
        size="small"
        placeholder="Model default"
        min={budget.minimum?.toString() ?? '1'}
        max={budget.maximum?.toString()}
        value={shown?.toString() ?? ''}
        onValueChange={setBudget}
        onBlur={clampTypedBudget}
        disabled={disabled}
        attributes={{ Input: { 'aria-label': 'Max Reasoning Tokens' } }}
      />
    </Stack>
  );
};
