// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { AccessibleTitle } from '@nemo/common/src/components/AccessibleTitle';
import { CreateFilesetStart } from '@studio/components/CreateFilesetStart';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { useBreadcrumbs } from '@studio/providers/breadcrumbs/useBreadcrumbs';
import { useStartHandoff } from '@studio/routes/NewDataDesignerJobRoute/useStartHandoff';
import { getDataDesignerJobListRoute } from '@studio/routes/utils';
import type { FC } from 'react';

export const NewDataDesignerJobRoute: FC = () => {
  const workspace = useWorkspaceFromPath();

  useBreadcrumbs({
    items: [
      { href: getDataDesignerJobListRoute(workspace), slotLabel: 'Data Designer' },
      { slotLabel: 'New fileset' },
    ],
  });

  const handleContinue = useStartHandoff(workspace);

  return (
    <AccessibleTitle title="Create a fileset">
      <CreateFilesetStart workspace={workspace} onContinue={handleContinue} />
    </AccessibleTitle>
  );
};
