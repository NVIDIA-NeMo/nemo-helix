// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Badge } from '@nvidia/foundations-react-core';
import { entityTagColor } from '@studio/routes/AnonymizerBuilderRoute/constants';
import type { FC } from 'react';

interface EntityLabelBadgeProps {
  readonly label: string;
}

export const EntityLabelBadge: FC<EntityLabelBadgeProps> = ({ label }) => (
  <Badge color={entityTagColor(label)} kind="outline">
    {label}
  </Badge>
);
