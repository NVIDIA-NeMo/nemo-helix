// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { AccessibleTitle } from '@nemo/common/src/components/AccessibleTitle';
import { PageHeader, Stack } from '@nvidia/foundations-react-core';
import { AgentSchedulesView } from '@studio/components/AgentSchedulesView';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { useBreadcrumbs } from '@studio/providers/breadcrumbs/useBreadcrumbs';
import type { FC } from 'react';

export const AgentSchedulesRoute: FC = () => {
  const workspace = useWorkspaceFromPath();
  useBreadcrumbs({ items: [{ slotLabel: 'Schedules' }] });

  return (
    <AccessibleTitle title={`Schedules for ${workspace}`}>
      <Stack className="h-full" gap="density-2xl" padding="density-2xl">
        <PageHeader
          className="p-0"
          slotHeading="Schedules"
          slotDescription="View recurring agent runs and their history, pause or resume a schedule, or run one now."
        />
        <AgentSchedulesView workspace={workspace} />
      </Stack>
    </AccessibleTitle>
  );
};
