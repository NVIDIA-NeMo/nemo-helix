// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { kebabCaseToTitleCase } from '@nemo/common/src/utils/formatters';
import { Flex, Tag } from '@nvidia/foundations-react-core';
import type { FC } from 'react';

export interface ValueTagsProps {
  /** Snake- or kebab-case values such as `tool_calling`, shown title-cased. */
  values: string[];
}

export const ValueTags: FC<ValueTagsProps> = ({ values }) => (
  <Flex gap="density-xs" wrap="wrap">
    {values.map((value) => (
      <Tag key={value} color="gray" kind="outline" density="compact" readOnly>
        {kebabCaseToTitleCase(value.replace(/_/g, '-'))}
      </Tag>
    ))}
  </Flex>
);
