// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { TooltipContent, TooltipRoot, TooltipTrigger } from '@nvidia/foundations-react-core';
import type { FC, ReactElement } from 'react';

interface DisabledReasonTooltipProps {
  readonly reason?: string;
  readonly children: ReactElement;
}

export const DisabledReasonTooltip: FC<DisabledReasonTooltipProps> = ({ reason, children }) => (
  <TooltipRoot disabled={!reason}>
    <TooltipTrigger asChild>{children}</TooltipTrigger>
    <TooltipContent>{reason}</TooltipContent>
  </TooltipRoot>
);
