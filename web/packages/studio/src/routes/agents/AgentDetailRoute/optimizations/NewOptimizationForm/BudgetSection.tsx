// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  Flex,
  Grid,
  RadioGroupInput,
  RadioGroupItem,
  RadioGroupRoot,
  Stack,
  Text,
} from '@nvidia/foundations-react-core';
import type { OptimizationFormValues } from '@studio/routes/agents/AgentDetailRoute/optimizations/NewOptimizationForm/formValues';
import {
  type BudgetId,
  OPTIMIZATION_BUDGETS,
} from '@studio/routes/agents/AgentDetailRoute/optimizations/optimizationCatalog';
import type { FC } from 'react';
import { useFormContext } from 'react-hook-form';

/** How many trials the sampler gets. More trials cost more agent runs but raise the odds the study
 *  finds a config that beats the current one. */
export const BudgetSection: FC = () => {
  const { watch, setValue, formState } = useFormContext<OptimizationFormValues>();
  const budget = watch('budget');

  return (
    <RadioGroupRoot
      kind="tile"
      name="budget"
      value={budget}
      disabled={formState.isSubmitting}
      onValueChange={(value) => setValue('budget', value as BudgetId, { shouldValidate: true })}
    >
      <Grid cols={{ base: 1, sm: 3 }} gap="4">
        {OPTIMIZATION_BUDGETS.map((option) => (
          <RadioGroupItem key={option.id}>
            <Stack gap="density-xs" className="flex-1">
              <Flex align="center" justify="between" gap="density-md">
                <Text kind="body/bold/md">{option.title}</Text>
                <RadioGroupInput value={option.id} />
              </Flex>
              <Text kind="body/regular/sm" color="secondary">
                {option.trials} trials · ~{option.estimatedMinutes} min
              </Text>
            </Stack>
          </RadioGroupItem>
        ))}
      </Grid>
    </RadioGroupRoot>
  );
};
