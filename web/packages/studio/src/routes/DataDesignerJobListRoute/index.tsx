// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { AccessibleTitle } from '@nemo/common/src/components/AccessibleTitle';
import type { CreateJobRequest as DataDesignerJobRequest } from '@nemo/sdk/generated/data-designer/schema';
import { START_OPTIONS } from '@studio/components/CreateFilesetStart/constants';
import { DescribeWithAiPanel } from '@studio/components/CreateFilesetStart/DescribeWithAiPanel';
import { NewDataDesignerView } from '@studio/components/CreateFilesetStart/NewDataDesignerView';
import { DataDesignerJobsDataView } from '@studio/components/dataViews/DataDesignerJobsDataView';
import { CreatePageLayout, type CreatePageTab } from '@studio/components/Layouts/CreatePageLayout';
import { StartSubPage } from '@studio/components/StartOptions/StartSubPage';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { useBreadcrumbs } from '@studio/providers/breadcrumbs/useBreadcrumbs';
import { useStartHandoff } from '@studio/routes/NewDataDesignerJobRoute/useStartHandoff';
import { type FC, useCallback, useState } from 'react';
import { Outlet } from 'react-router';

type Tab = 'new' | 'jobs';

const AI_OPTION = START_OPTIONS.find((option) => option.id === 'ai');

export const DataDesignerJobListRoute: FC = () => {
  const workspace = useWorkspaceFromPath();
  const handleContinue = useStartHandoff(workspace);

  // The page always opens on the create tab; the list is one tab over.
  const [selectedTab, setSelectedTab] = useState<Tab>('new');
  // The description typed on the create tab, once handed to the AI drafting step.
  const [aiPrompt, setAiPrompt] = useState<string | null>(null);
  // Set only once a generated draft validates, so Continue can never load a broken config.
  const [generatedJobRequest, setGeneratedJobRequest] = useState<DataDesignerJobRequest | null>(
    null
  );
  // Identity-stable so it can be a dependency of the AI panel's generate callback.
  const handleValidConfig = useCallback(
    (jobRequest: DataDesignerJobRequest | null) => setGeneratedJobRequest(jobRequest),
    []
  );

  useBreadcrumbs({ items: [{ slotLabel: 'Data Designer' }] });

  const tabs: CreatePageTab<Tab>[] = [
    {
      value: 'new',
      label: 'New Data Designer job',
      content: <NewDataDesignerView onContinue={handleContinue} onDescribe={setAiPrompt} />,
    },
    {
      value: 'jobs',
      label: 'Data Designer jobs',
      content: <DataDesignerJobsDataView />,
    },
  ];

  // Drafting from the typed description takes a page of its own, with Back returning here.
  if (aiPrompt !== null && AI_OPTION) {
    return (
      <AccessibleTitle title="Data Designer">
        <StartSubPage
          heading={AI_OPTION.title}
          headingDescription={AI_OPTION.description}
          onBack={() => {
            setAiPrompt(null);
            setGeneratedJobRequest(null);
          }}
          canContinue={generatedJobRequest !== null}
          onContinue={() => {
            if (generatedJobRequest) {
              handleContinue({ optionId: 'ai', jobRequest: generatedJobRequest });
            }
          }}
          blockedHint="Generate a valid config to continue."
        >
          <DescribeWithAiPanel
            workspace={workspace}
            onValidConfig={handleValidConfig}
            initialPrompt={aiPrompt}
          />
        </StartSubPage>
      </AccessibleTitle>
    );
  }

  return (
    <AccessibleTitle title="Data Designer">
      <CreatePageLayout
        title="Data Designer"
        tabs={tabs}
        selectedTab={selectedTab}
        onTabChange={setSelectedTab}
      />
      <Outlet />
    </AccessibleTitle>
  );
};
