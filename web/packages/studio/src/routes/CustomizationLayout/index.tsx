// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { SectionTabsLayout } from '@studio/components/Layouts/SectionTabsLayout';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { getCustomizationJobListRoute, getNewCustomizationJobRoute } from '@studio/routes/utils';
import type { FC } from 'react';

export const CustomizationLayout: FC = () => {
  const workspace = useWorkspaceFromPath();

  return (
    <SectionTabsLayout
      heading="Fine-tuning"
      description="Create, manage, and deploy fine-tuned models."
      tabs={[
        { value: 'new', label: 'Create', href: getNewCustomizationJobRoute(workspace) },
        { value: 'models', label: 'Models', href: getCustomizationJobListRoute(workspace) },
      ]}
    />
  );
};
