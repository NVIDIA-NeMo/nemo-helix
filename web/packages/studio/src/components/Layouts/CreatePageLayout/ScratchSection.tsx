// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Panel } from '@nvidia/foundations-react-core';
import { LevelHeading } from '@studio/components/Layouts/CreatePageLayout/LevelHeading';
import { StartCard } from '@studio/components/Layouts/CreatePageLayout/StartCard';
import type { ScratchSectionProps } from '@studio/components/Layouts/CreatePageLayout/types';
import { ADVANCED } from '@studio/components/StartOptions/levels';
import type { FC } from 'react';

/** The manual path: a panel holding the same card the templates use, handing off to the full form. */
export const ScratchSection: FC<ScratchSectionProps> = ({
  entity,
  onStartFromScratch,
  disabled,
}) => (
  <Panel
    elevation="low"
    density="standard"
    slotHeading={<LevelHeading title="Build from scratch" level={ADVANCED} />}
  >
    <StartCard
      name="Open the full form"
      description={`Configure every setting of the ${entity} yourself.`}
      onClick={onStartFromScratch}
      disabled={disabled}
    />
  </Panel>
);
