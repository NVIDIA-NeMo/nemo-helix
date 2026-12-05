// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { InfoCircle } from '@nemo/icons/icons';
import { Tooltip } from '@nvidia/foundations-react-core';
import type { ReactNode } from 'react';

interface LabelWithInfoProps {
  children: ReactNode;
  info: ReactNode;
}

export const LabelWithInfo = ({ children, info }: LabelWithInfoProps) => (
  <>
    {children}
    <Tooltip slotContent={info} side="bottom">
      <InfoCircle className="inline ml-density-sm" />
    </Tooltip>
  </>
);
