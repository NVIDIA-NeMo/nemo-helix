// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { RadioCard } from '@nemo/common/src/components/RadioCard';
import { RadioGroupRoot } from '@nvidia/foundations-react-core';
import { Controller, useFormContext } from 'react-hook-form';

export const PrivacyProtection = () => {
  const { control } = useFormContext();

  return (
    <Controller
      name="spec.config.privacy.dp_enabled"
      control={control}
      render={({ field }) => (
        <RadioGroupRoot
          name="privacy-level"
          value={field.value ? 'highest' : 'standard'}
          onValueChange={(value) => field.onChange(value === 'highest')}
          className="w-full"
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
            <RadioCard
              key={item.value}
              value={item.value}
              label={item.label}
              description={item.description}
              labelKind="label/regular/md"
              descriptionKind="body/regular/sm"
            />
          ))}
        </RadioGroupRoot>
      )}
    />
  );
};
