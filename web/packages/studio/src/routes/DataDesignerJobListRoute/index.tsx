// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { AccessibleTitle } from '@nemo/common/src/components/AccessibleTitle';
import { Stack } from '@nvidia/foundations-react-core';
import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { CREATE_SHORTCUT } from '@studio/components/CommandPalette/shortcuts';
import { DataDesignerJobsDataView } from '@studio/components/dataViews/DataDesignerJobsDataView';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { getNewDataDesignerJobRoute } from '@studio/routes/utils';
import type { FC } from 'react';
import { useNavigate } from 'react-router';

/** The Jobs tab of the Data Designer section. */
export const DataDesignerJobListRoute: FC = () => {
  const workspace = useWorkspaceFromPath();
  const navigate = useNavigate();

  usePageCommands([
    {
      id: 'create',
      title: 'New job',
      keywords: ['new', 'create', 'generate', 'data designer'],
      shortcut: CREATE_SHORTCUT,
      perform: () => navigate(getNewDataDesignerJobRoute(workspace)),
    },
  ]);

  return (
    <AccessibleTitle title="Data Designer jobs">
      <Stack className="h-full overflow-auto" gap="density-2xl" padding="density-2xl">
        <DataDesignerJobsDataView />
      </Stack>
    </AccessibleTitle>
  );
};
