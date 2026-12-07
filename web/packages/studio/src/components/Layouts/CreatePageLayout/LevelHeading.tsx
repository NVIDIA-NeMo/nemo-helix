// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Badge, Flex } from '@nvidia/foundations-react-core';
import type { StartOptionTag } from '@studio/components/StartOptions/types';
import type { FC } from 'react';

interface LevelHeadingProps {
  readonly title: string;
  /** How much the section asks of the user, from `StartOptions/levels`. */
  readonly level: StartOptionTag;
}

/** A section title with its level badge beside it. The badge belongs to the section, not its options. */
export const LevelHeading: FC<LevelHeadingProps> = ({ title, level }) => (
  <Flex align="center" gap="3">
    <span>{title}</span>
    <Badge kind={level.kind} color={level.color} size="medium">
      {level.label}
    </Badge>
  </Flex>
);
