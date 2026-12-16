// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { AccessibleTitle } from '@nemo/common/src/components/AccessibleTitle';
import type { FilesetOutput } from '@nemo/sdk/generated/platform/schema';
import { PageHeader, Stack } from '@nvidia/foundations-react-core';
import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { CREATE_SHORTCUT } from '@studio/components/CommandPalette/shortcuts';
import { DatasetsTable } from '@studio/components/DatasetsTable';
import { NewDatasetButton } from '@studio/components/NewDatasetButton';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { useBreadcrumbs } from '@studio/providers/breadcrumbs/useBreadcrumbs';
import { ActionMenu } from '@studio/routes/FilesetListRoute/ActionMenu';
import { getDatasetDetailRoute, getWorkspaceDatasetsRoute } from '@studio/routes/utils';
import { type FC, useCallback, useState } from 'react';
import { useNavigate } from 'react-router';

export const DatasetListRoute: FC = () => {
  const navigate = useNavigate();
  const workspace = useWorkspaceFromPath();

  useBreadcrumbs({
    items: [{ href: getWorkspaceDatasetsRoute(workspace), slotLabel: 'Datasets' }],
  });

  const [isCreateOpen, setCreateOpen] = useState(false);

  usePageCommands([
    {
      id: 'create',
      title: 'Create dataset',
      keywords: ['new', 'create', 'upload', 'add'],
      shortcut: CREATE_SHORTCUT,
      perform: () => setCreateOpen(true),
    },
  ]);

  const getDatasetRoute = useCallback(
    (dataset: FilesetOutput) => getDatasetDetailRoute(workspace, dataset.name),
    [workspace]
  );

  const handleDatasetNav = useCallback(
    (dataset: FilesetOutput) => {
      navigate(getDatasetRoute(dataset));
    },
    [navigate, getDatasetRoute]
  );

  return (
    <AccessibleTitle title="Datasets">
      <Stack className="h-full" gap="density-2xl" padding="density-2xl">
        <PageHeader
          className="p-0"
          slotHeading="Datasets"
          slotDescription="View and manage datasets for model training and evaluation data."
          slotActions={
            <NewDatasetButton color="brand" open={isCreateOpen} onOpenChange={setCreateOpen} />
          }
        />
        <DatasetsTable
          getDatasetRoute={getDatasetRoute}
          renderRowActions={(dataset, { onDatasetDeleted }) => (
            <ActionMenu
              dataset={dataset}
              onNavigateToDetails={handleDatasetNav}
              onDatasetDeleted={onDatasetDeleted}
            />
          )}
        />
      </Stack>
    </AccessibleTitle>
  );
};
