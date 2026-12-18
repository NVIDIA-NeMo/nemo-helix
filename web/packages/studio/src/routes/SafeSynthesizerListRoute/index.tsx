// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { AccessibleTitle } from '@nemo/common/src/components/AccessibleTitle';
import { Link } from '@nemo/common/src/components/PrefetchLink';
import { Button, PageHeader, Stack } from '@nvidia/foundations-react-core';
import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { CREATE_SHORTCUT } from '@studio/components/CommandPalette/shortcuts';
import { GenerateJobsDataView } from '@studio/components/dataViews/SafeSynthesizerJobsDataView';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { useBreadcrumbs } from '@studio/providers/breadcrumbs/useBreadcrumbs';
import { getNewSafeSynthesizerRoute } from '@studio/routes/utils';
import type { FC } from 'react';
import { Outlet, useNavigate } from 'react-router';

export const SafeSynthesizerListRoute: FC = () => {
  const workspace = useWorkspaceFromPath();
  const navigate = useNavigate();

  useBreadcrumbs({ items: [{ slotLabel: 'Safe Synthesizer' }] });

  usePageCommands([
    {
      id: 'create',
      title: 'Synthesize data',
      keywords: ['new', 'create', 'job', 'synthetic'],
      shortcut: CREATE_SHORTCUT,
      perform: () => navigate(getNewSafeSynthesizerRoute(workspace)),
    },
  ]);

  return (
    <AccessibleTitle title="Safe Synthesizer">
      <Stack className="h-full" gap="density-2xl" padding="density-2xl">
        <PageHeader
          className="p-0"
          slotHeading="Safe Synthesizer"
          slotDescription="Create and monitor safe, synthetic data jobs for fine-tuning, sharing, and analysis."
          slotActions={
            <Button asChild color="brand">
              <Link to={getNewSafeSynthesizerRoute(workspace)}>Synthesize Data</Link>
            </Button>
          }
        />
        <GenerateJobsDataView />
      </Stack>
      <Outlet />
    </AccessibleTitle>
  );
};
