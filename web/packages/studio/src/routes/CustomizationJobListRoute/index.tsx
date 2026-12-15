// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { AccessibleTitle } from '@nemo/common/src/components/AccessibleTitle';
import { useModelsGetModel } from '@nemo/sdk/generated/platform/models';
import type { Adapter, ModelEntity } from '@nemo/sdk/generated/platform/schema';
import { Button, Flex, PageHeader, Stack } from '@nvidia/foundations-react-core';
import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { CREATE_SHORTCUT } from '@studio/components/CommandPalette/shortcuts';
import { CustomModelsDataView } from '@studio/components/dataViews/CustomModelsDataView';
import { CustomizeModelButton } from '@studio/components/dataViews/CustomModelsDataView/CustomizeModelButton';
import { InProgressCustomizationsTable } from '@studio/components/dataViews/InProgressCustomizationsTable';
import { ModelPanel } from '@studio/components/sidePanels/ModelPanels/ModelPanel';
import {
  isModelPanelTab,
  MODEL_PANEL_DEFAULT_TAB,
  type ModelPanelTab,
} from '@studio/components/sidePanels/ModelPanels/ModelPanel/constants';
import { MODEL_DETAILS_ENABLED } from '@studio/constants/environment';
import { ROUTE_PARAMS } from '@studio/constants/routes';
import { useCustomizationJobForModel } from '@studio/hooks/useCustomizationJobForModel';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { useBreadcrumbs } from '@studio/providers/breadcrumbs/useBreadcrumbs';
import {
  getEvaluationResultsRoute,
  getModelDetailRoute,
  getNewCustomizationJobRoute,
  getWorkspaceCustomizationJobListRoute,
} from '@studio/routes/utils';
import type { FC } from 'react';
import { Navigate, useNavigate, useParams, useSearchParams } from 'react-router';

export const CustomizationJobListRoute: FC = () => {
  const workspace = useWorkspaceFromPath();
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const params = useParams();
  const modelName = params[ROUTE_PARAMS.modelName];
  const adapterName = params[ROUTE_PARAMS.adapterName];
  const modelTab = params[ROUTE_PARAMS.modelTab];
  const isValidTab = isModelPanelTab(modelTab);

  const { data: selectedModel, isLoading: isModelLoading } = useModelsGetModel(
    workspace,
    modelName ?? '',
    undefined,
    { query: { enabled: isValidTab && !!workspace && !!modelName } }
  );
  const selectedAdapter = adapterName
    ? (selectedModel?.adapters?.find((a) => a.name === adapterName) ?? null)
    : null;
  const isPanelResolved = !!selectedModel && (!adapterName || !!selectedAdapter);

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

  const handleClosePanel = () => {
    navigate(getWorkspaceCustomizationJobListRoute(workspace, { searchParams }), {
      replace: true,
    });
  };

  if ((modelName || modelTab !== undefined) && !isValidTab) {
    return (
      <Navigate
        replace
        to={getWorkspaceCustomizationJobListRoute(workspace, {
          model: modelName,
          adapter: adapterName,
          tab: MODEL_PANEL_DEFAULT_TAB,
          searchParams,
        })}
      />
    );
  }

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
                  tab,
                })
              );
              return;
            }
            navigate(
              getWorkspaceCustomizationJobListRoute(workspace, {
                model: model.name,
                adapter: adapter?.name,
                tab,
                searchParams,
              }),
              { replace: true }
            );
          }}
        />
      </Stack>

      <ModelPanel
        open={!!modelName && (isModelLoading || isPanelResolved)}
        loading={isModelLoading}
        model={isPanelResolved ? selectedModel : undefined}
        // An adapter row shows that adapter's run and nothing else: the user asked about
        // the adapter, and offering the base's run alongside invites attributing one to
        // the other. The panel itself stays agnostic -- this is the caller's choice.
        customizationJobId={selectedAdapter ? undefined : modelJobName}
        adapter={selectedAdapter}
        adapterJobId={adapterJobName}
        onOpenChange={(open) => !open && handleClosePanel()}
        defaultTab={modelTab}
        onTabChange={(tab) =>
          navigate(
            getWorkspaceCustomizationJobListRoute(workspace, {
              model: modelName,
              adapter: adapterName,
              tab,
              searchParams,
            })
          )
        }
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
