// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Badge } from '@nvidia/foundations-react-core';
import type { FC } from 'react';

/** Display label and colour for each experiment type. */
const TYPE_BADGES = {
  model: { label: 'Model', color: 'blue' },
  agent: { label: 'Agent', color: 'purple' },
} as const;

export type ExperimentTypeBadgeType = keyof typeof TYPE_BADGES;

interface ExperimentTypeBadgeProps {
  /** The experiment's type. Absent or null renders nothing: an untyped experiment, including every
   *  one created before the field existed, is simply unlabelled rather than marked "unknown". */
  type: ExperimentTypeBadgeType | null | undefined;
  className?: string;
}

/** Says whether an experiment groups evaluations of models or of agents. */
export const ExperimentTypeBadge: FC<ExperimentTypeBadgeProps> = ({ type, className }) => {
  if (!type) {
    return null;
  }
  const { label, color } = TYPE_BADGES[type];
  return (
    <Badge color={color} kind="solid" className={className}>
      {label}
    </Badge>
  );
};
