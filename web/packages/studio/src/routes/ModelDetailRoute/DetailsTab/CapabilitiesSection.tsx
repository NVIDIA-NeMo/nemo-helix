// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { kebabCaseToTitleCase } from '@nemo/common/src/utils/formatters';
import type { ModelEntity } from '@nemo/sdk/generated/platform/schema';
import { Badge, Flex } from '@nvidia/foundations-react-core';
import type { FC } from 'react';

const toLabel = (value: string) => kebabCaseToTitleCase(value.replace(/_/g, '-'));

export const Chips: FC<{ values: string[]; justify?: 'start' | 'end' }> = ({
  values,
  justify = 'end',
}) => (
  <Flex gap="density-xs" wrap="wrap" justify={justify}>
    {values.map((value) => (
      <Badge key={value} kind="outline" color="gray">
        {toLabel(value)}
      </Badge>
    ))}
  </Flex>
);

/** What the model can do, as wrapping tags: tool calling, reasoning and so on. */
export const CapabilityTags: FC<{ model: ModelEntity }> = ({ model }) => {
  const capabilities = model.metadata?.capabilities;
  return capabilities?.length ? <Chips values={capabilities} justify="start" /> : null;
};
