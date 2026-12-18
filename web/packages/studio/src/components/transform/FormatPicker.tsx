// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  Flex,
  Label,
  RadioGroupInput,
  RadioGroupItem,
  RadioGroupRoot,
  Stack,
  Text,
} from '@nvidia/foundations-react-core';
import { OUTPUT_FORMATS } from '@studio/components/transform/formats';
import type { TransformMapping } from '@studio/components/transform/useTransformMapping';
import type { FC } from 'react';

interface Props {
  mapping: TransformMapping;
  label?: string;
}

/** Target-format selector: the first decision of every transform. */
export const FormatPicker: FC<Props> = ({ mapping, label = 'Target format' }) => (
  <Stack gap="density-sm">
    <Label className="font-bold">{label}</Label>
    <RadioGroupRoot
      kind="tile"
      name="transform-format"
      value={mapping.format.id}
      onValueChange={mapping.setFormat}
    >
      <div className="grid grid-cols-3 gap-density-md">
        {OUTPUT_FORMATS.map((option) => (
          <RadioGroupItem key={option.id}>
            <Stack gap="density-xs" className="flex-1">
              <Flex align="center" justify="between" gap="density-md">
                <Text kind="body/bold/md">{option.label}</Text>
                <RadioGroupInput value={option.id} />
              </Flex>
              <Text kind="body/regular/sm" color="secondary">
                {option.description}
              </Text>
            </Stack>
          </RadioGroupItem>
        ))}
      </div>
    </RadioGroupRoot>
  </Stack>
);
