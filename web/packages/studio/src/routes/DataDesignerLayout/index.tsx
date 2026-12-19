// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { SectionTabsLayout } from '@studio/components/Layouts/SectionTabsLayout';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { getDataDesignerJobListRoute, getNewDataDesignerJobRoute } from '@studio/routes/utils';
import type { FC } from 'react';

export const DataDesignerLayout: FC = () => {
  const workspace = useWorkspaceFromPath();

  return (
    <SectionTabsLayout
      heading="Data Designer"
      description="Generate synthetic datasets, and manage the jobs that build them."
      tabs={[
        {
          value: 'new',
          label: 'Create',
          href: getNewDataDesignerJobRoute(workspace),
          description:
            'Generate synthetic data visually — no JSON to write. Start from a template, or describe what you need and let AI lay out the columns.',
        },
        {
          value: 'jobs',
          label: 'Jobs',
          href: getDataDesignerJobListRoute(workspace),
          description: 'Create and manage data designer jobs to generate or transform datasets.',
        },
      ]}
    />
  );
};
