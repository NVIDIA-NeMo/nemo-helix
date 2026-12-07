// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Text } from '@nvidia/foundations-react-core';
import type { FC } from 'react';

/** A rule with "OR" in the middle: horizontal when the columns stack, vertical from `lg` up. */
export const OrDivider: FC = () => (
  <div aria-hidden className="flex items-center gap-3 lg:flex-col">
    <span className="border-base flex-1 border-t lg:border-l lg:border-t-0" />
    <Text kind="label/semibold/sm" className="text-secondary">
      OR
    </Text>
    <span className="border-base flex-1 border-t lg:border-l lg:border-t-0" />
  </div>
);
