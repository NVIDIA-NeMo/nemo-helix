// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  Flex,
  RadioGroupInput,
  RadioGroupItem,
  RadioGroupRoot,
  Stack,
  Text,
} from '@nvidia/foundations-react-core';
import { Controller, useFormContext } from 'react-hook-form';

export const PrivacyProtection = () => {
  const { control } = useFormContext();

  return (
    <Controller
      name="spec.config.privacy.dp_enabled"
      control={control}
      render={({ field }) => (
        <RadioGroupRoot
          kind="tile"
          name="privacy-level"
          value={field.value ? 'highest' : 'standard'}
          onValueChange={(value) => field.onChange(value === 'highest')}
        >
          {[
            {
              value: 'standard',
              label: 'Standard Privacy (Default)',
              description:
                'Uses the standard privacy inherent in synthetic data generation, balancing privacy and quality. This option is faster and generally more reliable.',
            },
            {
              value: 'highest',
              label: 'Highest Privacy (Advanced)',
              description:
                'Applies Differential Privacy, the gold standard of privacy, during training. This process adds noise to provide mathematical guarantees of privacy, but could result in lower quality results and/or longer training time.',
            },
          ].map((item) => (
            <RadioGroupItem key={item.value}>
              <Stack gap="density-xs">
                <Flex align="center" gap="2">
                  <RadioGroupInput value={item.value} />
                  <Text kind="label/regular/md">{item.label}</Text>
                </Flex>
                <Text kind="body/regular/sm" color="secondary" className="pl-6">
                  {item.description}
                </Text>
              </Stack>
            </RadioGroupItem>
          ))}
        </RadioGroupRoot>
      )}
    />
  );
};
