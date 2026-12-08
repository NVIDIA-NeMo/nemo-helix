// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { PageHeader, Stack, TabsList, TabsRoot, TabsTrigger } from '@nvidia/foundations-react-core';
import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { getGenerateJobRoute, getGenerateJobReportRoute } from '@studio/routes/utils';
import type { FC } from 'react';
import { useNavigate } from 'react-router';

interface SafeSynthesizerNavigationProps {
  selected: 'summary' | 'report';
  jobName: string;
}

export const SafeSynthesizerNavigation: FC<SafeSynthesizerNavigationProps> = ({
  selected,
  jobName,
}) => {
  const workspace = useWorkspaceFromPath();
  const navigate = useNavigate();

  const tabs = [
    { value: 'summary', label: 'Summary', route: getGenerateJobRoute(workspace, jobName) },
    { value: 'report', label: 'Report', route: getGenerateJobReportRoute(workspace, jobName) },
  ] as const;

  usePageCommands(
    tabs.map((tab) => ({
      id: `tab.${tab.value}`,
      title: `Go to ${tab.label} tab`,
      keywords: ['Safe Synthesizer Job', 'tab'],
      enabled: tab.value !== selected,
      perform: () => navigate(tab.route),
    }))
  );

  return (
    <Stack gap="density-2xl">
      <PageHeader slotHeading="Safe Synthesizer Job" />
      <TabsRoot value={selected}>
        <TabsList>
          {tabs.map((tab) => (
            <TabsTrigger key={tab.value} value={tab.value} onClick={() => navigate(tab.route)}>
              {tab.label}
            </TabsTrigger>
          ))}
        </TabsList>
      </TabsRoot>
    </Stack>
  );
};
