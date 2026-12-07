// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { AccessibleTitle } from '@nemo/common/src/components/AccessibleTitle';
import type { Adapter, ModelEntity } from '@nemo/sdk/generated/platform/schema';
import { Button, Flex, Spinner, Stack } from '@nvidia/foundations-react-core';
import { NewFineTuningView } from '@studio/components/CreateCustomizationStart/NewFineTuningView';
import type { StartSelection } from '@studio/components/CreateCustomizationStart/types';
import { CustomModelsDataView } from '@studio/components/dataViews/CustomModelsDataView';
import { CustomizeModelButton } from '@studio/components/dataViews/CustomModelsDataView/CustomizeModelButton';
import { InProgressCustomizationsTable } from '@studio/components/dataViews/InProgressCustomizationsTable';
import { CreatePageLayout, type CreatePageTab } from '@studio/components/Layouts/CreatePageLayout';
import {
  ModelPanel,
  type ModelPanelTab,
} from '@studio/components/sidePanels/ModelPanels/ModelPanel';
import { StartSubPage } from '@studio/components/StartOptions/StartSubPage';
import { MODEL_DETAILS_ENABLED } from '@studio/constants/environment';
import { useCustomizationJobForModel } from '@studio/hooks/useCustomizationJobForModel';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { useBreadcrumbs } from '@studio/providers/breadcrumbs/useBreadcrumbs';
import { ModelDetailTab } from '@studio/routes/ModelDetailRoute/constants';
import {
  getEvaluationResultsRoute,
  getModelDetailRoute,
  getNewCustomizationFormRoute,
} from '@studio/routes/utils';
import type { CustomizationFormFields } from '@studio/util/forms/customization';
import { type FC, lazy, Suspense, useState } from 'react';
import { useNavigate } from 'react-router';

type Tab = 'new' | 'models';

// Inlines the customizer skill's references (~75 KB), so it loads only once AI is picked.
const DescribeWithAiPanel = lazy(() =>
  import('@studio/components/CreateCustomizationStart/DescribeWithAiPanel').then((module) => ({
    default: module.DescribeWithAiPanel,
  }))
);

export const CustomizationJobListRoute: FC = () => {
  const workspace = useWorkspaceFromPath();
  const navigate = useNavigate();
  // The page always opens on the create tab; the list is one tab over.
  const [pageTab, setPageTab] = useState<Tab>('new');
  // The goal typed on the create tab, once handed to the AI drafting step; null otherwise.
  const [aiPrompt, setAiPrompt] = useState<string | null>(null);
  const [draftValues, setDraftValues] = useState<CustomizationFormFields | null>(null);
  const [selectedModel, setSelectedModel] = useState<ModelEntity | null>(null);
  const [selectedAdapter, setSelectedAdapter] = useState<Adapter | null>(null);
  const [selectedTab, setSelectedTab] = useState<'model-details' | 'chat-playground'>(
    'model-details'
  );

  useBreadcrumbs({
    items: [{ slotLabel: 'Fine-tuning' }],
  });

  // Resolved from each entity in its own right: an adapter's run is not its base model's
  // run, and the two may even live in different workspaces.
  const { jobName: modelJobName } = useCustomizationJobForModel(selectedModel);
  const { jobName: adapterJobName } = useCustomizationJobForModel(selectedAdapter);

  const handleContinue = (selection: StartSelection) => {
    // Template and AI values go as router state rather than in the URL: they are a whole form
    // payload, and the provisioning behind them has already happened by the time we get here.
    navigate(
      getNewCustomizationFormRoute(workspace),
      selection.optionId === 'scratch'
        ? undefined
        : {
            state: {
              initialValues: selection.initialValues,
              savedTemplateName: selection.savedTemplateName,
            },
          }
    );
  };

  const tabs: CreatePageTab<Tab>[] = [
    {
      value: 'new',
      label: 'New fine-tuning job',
      content: (
        <NewFineTuningView
          workspace={workspace}
          onContinue={handleContinue}
          onDescribe={setAiPrompt}
        />
      ),
    },
    {
      value: 'models',
      label: 'Fine-tuned models',
      content: (
        <Stack className="h-full w-full min-w-0" gap="density-2xl">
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
      ),
    },
  ];

  // Drafting a job from the typed goal needs a base model and dataset, so it takes a page of
  // its own, with Back returning to the create tab.
  if (aiPrompt !== null) {
    return (
      <AccessibleTitle title={`Describe a fine-tune for ${workspace}`}>
        <StartSubPage
          heading="Describe with AI"
          headingDescription="Pick a model and dataset and describe your goal. AI drafts the training settings — then you review everything in the form."
          onBack={() => {
            setAiPrompt(null);
            setDraftValues(null);
          }}
          canContinue={draftValues !== null}
          onContinue={() => {
            if (draftValues) handleContinue({ optionId: 'ai', initialValues: draftValues });
          }}
          blockedHint="Draft settings that pass the checks to continue."
        >
          <Suspense
            fallback={
              <Flex align="center" justify="center" className="h-64">
                <Spinner size="medium" aria-label="Loading..." />
              </Flex>
            }
          >
            <DescribeWithAiPanel
              workspace={workspace}
              onDraft={setDraftValues}
              initialPrompt={aiPrompt}
            />
          </Suspense>
        </StartSubPage>
      </AccessibleTitle>
    );
  }

  return (
    <AccessibleTitle title={`Fine-tuning for ${workspace}`}>
      <CreatePageLayout
        title="Fine-tuning"
        tabs={tabs}
        selectedTab={pageTab}
        onTabChange={setPageTab}
      />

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
