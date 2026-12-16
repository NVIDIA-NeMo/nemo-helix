// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { AccessibleTitle } from '@nemo/common/src/components/AccessibleTitle';
import { Link } from '@nemo/common/src/components/PrefetchLink';
import { Button, PageHeader, Stack } from '@nvidia/foundations-react-core';
import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { CREATE_SHORTCUT } from '@studio/components/CommandPalette/shortcuts';
import { AnonymizerJobsDataView } from '@studio/components/dataViews/AnonymizerJobsDataView';
import { ANONYMIZER_ENABLED } from '@studio/constants/environment';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { useBreadcrumbs } from '@studio/providers/breadcrumbs/useBreadcrumbs';
import { getNewAnonymizerRoute } from '@studio/routes/utils';
import type { FC } from 'react';
import { Outlet, useNavigate } from 'react-router';

export const AnonymizerListRoute: FC | null = ANONYMIZER_ENABLED
  ? () => {
      const workspace = useWorkspaceFromPath();
      const navigate = useNavigate();

      useBreadcrumbs({ items: [{ slotLabel: 'Anonymizer' }] });

      usePageCommands([
        {
          id: 'create',
          title: 'Anonymize data',
          keywords: ['new', 'create', 'job', 'pii'],
          shortcut: CREATE_SHORTCUT,
          perform: () => navigate(getNewAnonymizerRoute(workspace)),
        },
      ]);

      return (
        <AccessibleTitle title="Anonymizer">
          <Stack className="h-full" gap="density-2xl" padding="density-2xl">
            <PageHeader
              className="p-0"
              slotHeading="Anonymizer"
              slotDescription="Detect and protect PII in your datasets through context-aware replacement and rewriting."
              slotActions={
                <Button asChild color="brand">
                  <Link to={getNewAnonymizerRoute(workspace)}>Anonymize Data</Link>
                </Button>
              }
            />
            <AnonymizerJobsDataView />
          </Stack>
          <Outlet />
        </AccessibleTitle>
      );
    }
  : null;
