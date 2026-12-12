// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { AccessibleTitle } from '@nemo/common/src/components/AccessibleTitle';
import type { Adapter, ModelEntity } from '@nemo/sdk/generated/platform/schema';
import { Button, Flex, PageHeader, Stack } from '@nvidia/foundations-react-core';
import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { CREATE_SHORTCUT } from '@studio/components/CommandPalette/shortcuts';
import { CustomModelsDataView } from '@studio/components/dataViews/CustomModelsDataView';
import { CustomizeModelButton } from '@studio/components/dataViews/CustomModelsDataView/CustomizeModelButton';
import { InProgressCustomizationsTable } from '@studio/components/dataViews/InProgressCustomizationsTable';
import {
  ModelPanel,
  type ModelPanelTab,
} from '@studio/components/sidePanels/ModelPanels/ModelPanel';
import { MODEL_DETAILS_ENABLED } from '@studio/constants/environment';
import { useCustomizationJobForModel } from '@studio/hooks/useCustomizationJobForModel';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { useBreadcrumbs } from '@studio/providers/breadcrumbs/useBreadcrumbs';
import { ModelDetailTab } from '@studio/routes/ModelDetailRoute/constants';
import {
  getEvaluationResultsRoute,
  getModelDetailRoute,
  getNewCustomizationJobRoute,
} from '@studio/routes/utils';
import { type FC, useState } from 'react';
import { useNavigate } from 'react-router';

export const CustomizationJobListRoute: FC = () => {
  const workspace = useWorkspaceFromPath();
  const navigate = useNavigate();
  const [selectedModel, setSelectedModel] = useState<ModelEntity | null>(null);
  const [selectedAdapter, setSelectedAdapter] = useState<Adapter | null>(null);
  const [selectedTab, setSelectedTab] = useState<'model-details' | 'chat-playground'>(
    'model-details'
  );

  useBreadcrumbs({
    items: [{ slotLabel: 'Fine-tuning' }],
  });

  usePageCommands([
    {
      id: 'create',
      title: 'Customize a model',
      keywords: ['new', 'create', 'fine-tune', 'train', 'customization', 'job'],
      shortcut: CREATE_SHORTCUT,
      perform: () => navigate(getNewCustomizationJobRoute(workspace)),
    },
  ]);

  // Resolved from each entity in its own right: an adapter's run is not its base model's
  // run, and the two may even live in different workspaces.
  const { jobName: modelJobName } = useCustomizationJobForModel(selectedModel);
  const { jobName: adapterJobName } = useCustomizationJobForModel(selectedAdapter);

  return (
    <AccessibleTitle title={`Fine-tuning for ${workspace}`}>
      <Stack className="h-full" gap="density-2xl" padding="density-2xl">
        <PageHeader
          className="p-0"
          slotHeading="Fine-tuning"
          slotDescription="Create, manage, and deploy fine-tuned models."
          slotActions={<CustomizeModelButton workspace={workspace} />}
        />
        {/*
          Above the catalogue, not merged into it: a run has no model entity until its
          last step, so these rows describe jobs rather than models and cannot share the
          table's sorting, filtering or row actions.
        */}
        <InProgressCustomizationsTable workspace={workspace} />
        <CustomModelsDataView
          workspace={workspace}
          onRowClick={(model: ModelEntity, tab: ModelPanelTab, adapter?: Adapter) => {
            if (MODEL_DETAILS_ENABLED) {
              navigate(
                getModelDetailRoute(workspace, model.name, {
                  adapterName: adapter?.name,
                  tab: tab === 'chat-playground' ? ModelDetailTab.Chat : undefined,
                })
              );
              return;
            }
            setSelectedModel(model);
            setSelectedAdapter(adapter ?? null);
            setSelectedTab(tab);
          }}
        />
      </Stack>

      <ModelPanel
        open={!!selectedModel}
        model={selectedModel ?? undefined}
        // An adapter row shows that adapter's run and nothing else: the user asked about
        // the adapter, and offering the base's run alongside invites attributing one to
        // the other. The panel itself stays agnostic -- this is the caller's choice.
        customizationJobId={selectedAdapter ? undefined : modelJobName}
        adapter={selectedAdapter}
        adapterJobId={adapterJobName}
        onOpenChange={(open) => {
          if (!open) {
            setSelectedModel(null);
            setSelectedAdapter(null);
          }
        }}
        defaultTab={selectedTab}
        overviewProps={{
          slotActions: (
            <Flex gap="density-md" align="center">
              {selectedModel && (
                <CustomizeModelButton model={selectedModel} workspace={workspace} />
              )}
              <Button
                className="flex-1"
                kind="secondary"
                size="small"
                onClick={() => navigate(getEvaluationResultsRoute(workspace))}
              >
                Evaluate this Model
              </Button>
            </Flex>
          ),
        }}
      />
    </AccessibleTitle>
  );
};
