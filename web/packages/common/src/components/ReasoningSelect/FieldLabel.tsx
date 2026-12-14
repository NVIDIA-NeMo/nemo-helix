// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { InfoCircle } from '@nemo/icons/icons';
import { Flex, Text, Tooltip } from '@nvidia/foundations-react-core';
import type { FC, ReactNode } from 'react';

export const FieldLabel: FC<{ label: string; info: ReactNode }> = ({ label, info }) => (
  <Flex direction="row" align="center" gap="density-xs">
    <Text kind="label/bold/sm">{label}</Text>
    <Tooltip slotContent={info} side="top">
      <InfoCircle size="12" className="shrink-0" />
    </Tooltip>
  </Flex>
);
