// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { EditColumnsMenu } from '@nemo/common/src/components/DataView/internal';
import { LayoutColumns } from '@nemo/icons/icons';
import type { FC } from 'react';

/** The "Columns" toolbar button shared by the Intake traces and spans tables. */
export const IntakeColumnsMenu: FC = () => (
  <EditColumnsMenu
    kind="secondary"
    showChevron={false}
    slotContent={<div aria-hidden className="h-0 w-[230px]" />}
  >
    <>
      <LayoutColumns />
      <span className="hide-mobile">Columns</span>
    </>
  </EditColumnsMenu>
);
