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
import { FormSection } from '@studio/components/NewCustomizationForm/FormSection';
import type { CustomizationFormFields } from '@studio/util/forms/customization';
import { useFormContext } from 'react-hook-form';

const BACKENDS = [
  {
    value: 'automodel' as const,
    title: 'Automodel',
    description:
      'Multi-GPU distributed training. Supports SFT and knowledge distillation with LoRA or full-weight fine-tuning.',
  },
  {
    value: 'unsloth' as const,
    title: 'Unsloth',
    description:
      'Single-GPU, memory-efficient training via 4-bit quantization. Ideal for smaller hardware with fast iteration.',
  },
  {
    value: 'rl' as const,
    title: 'RL',
    description:
      'Reinforcement learning via DPO on preference pairs or GRPO with a reward environment.',
  },
];

export const BackendSelectionSection = () => {
  const { watch, setValue, formState } = useFormContext<CustomizationFormFields>();
  const backend = watch('backend');
  const disabled = formState.isSubmitting;

  return (
    <FormSection title="Training Backend">
      <RadioGroupRoot
        kind="tile"
        name="backend"
        value={backend}
        onValueChange={(v) =>
          setValue('backend', v as CustomizationFormFields['backend'], { shouldValidate: false })
        }
        disabled={disabled}
      >
        <div className="grid grid-cols-2 gap-4">
          {BACKENDS.map((b) => (
            <RadioGroupItem key={b.value}>
              <Stack gap="density-xs" className="flex-1">
                <Flex align="center" justify="between" gap="density-md">
                  <Text kind="body/bold/lg">{b.title}</Text>
                  <RadioGroupInput value={b.value} />
                </Flex>
                <Text kind="body/regular/md" color="secondary">
                  {b.description}
                </Text>
              </Stack>
            </RadioGroupItem>
          ))}
        </div>
      </RadioGroupRoot>
    </FormSection>
  );
};
