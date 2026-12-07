// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Badge } from '@nvidia/foundations-react-core';
import { formatFlag } from '@studio/components/AnonymizerRecordView/rewriteMetrics';
import type { FC } from 'react';

interface RewriteFlagBadgeProps {
  readonly value: boolean | null;
}

export const RewriteFlagBadge: FC<RewriteFlagBadgeProps> = ({ value }) => {
  if (value === null) {
    return (
      <Badge color="gray" kind="outline">
        {formatFlag(value)}
      </Badge>
    );
  }
  return (
    <Badge color={value ? 'red' : 'gray'} kind="solid">
      {formatFlag(value)}
    </Badge>
  );
};
