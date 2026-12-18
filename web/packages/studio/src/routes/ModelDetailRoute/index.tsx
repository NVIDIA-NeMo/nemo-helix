// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { AccessibleTitle } from '@nemo/common/src/components/AccessibleTitle';
import { CopyButton } from '@nemo/common/src/components/CopyButton';
import { ErrorMessage } from '@nemo/common/src/components/ErrorMessage';
import { Link } from '@nemo/common/src/components/PrefetchLink';
import { getURNFromNamedEntityRef } from '@nemo/common/src/namedEntity';
import { formatFinetuningType } from '@nemo/common/src/utils/formatters';
import {
  isBaseModel,
  toInferenceModelEntityId,
  toInferenceModelName,
} from '@nemo/common/src/utils/models';
import { getJobRefetchInterval } from '@nemo/common/src/utils/query';
import { Anchor, Badge, Stack, TabsContent } from '@nvidia/foundations-react-core';
import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { CustomizationOverview } from '@studio/components/CustomizationOverview';
import { EvaluationResultsDataView } from '@studio/components/dataViews/EvaluationResultsDataView';
import { DetailPageLayout, type DetailPageTab } from '@studio/components/Layouts/DetailPageLayout';
import { Loading } from '@studio/components/Layouts/Loading';
import { DEFAULT_NAMESPACE } from '@studio/constants/constants';
import { CUSTOMIZER_ENABLED } from '@studio/constants/environment';
import { ROUTE_PARAMS } from '@studio/constants/routes';
import { LIVE_STATUSES } from '@studio/hooks/useBaseModelDeploymentReadiness';
import { useCustomizationJob } from '@studio/hooks/useCustomizationJob';
import { canFineTuneModel } from '@studio/hooks/useModelCustomizationEligibility';
import { useModelLineage } from '@studio/hooks/useModelLineage';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { useBreadcrumbs } from '@studio/providers/breadcrumbs/useBreadcrumbs';
import { LogsTab } from '@studio/routes/CustomizationJobDetailsRoute/LogsTab';
import { AdaptersTab } from '@studio/routes/ModelDetailRoute/AdaptersTab';
import { type ModelDetailParent, ModelDetailTab } from '@studio/routes/ModelDetailRoute/constants';
import { DeploymentTab } from '@studio/routes/ModelDetailRoute/DeploymentTab';
import { DetailsTab } from '@studio/routes/ModelDetailRoute/DetailsTab';
import { FilesTab } from '@studio/routes/ModelDetailRoute/FilesTab';
import { ModelDetailActions } from '@studio/routes/ModelDetailRoute/ModelDetailActions';
import { useModelTabRoute } from '@studio/routes/ModelDetailRoute/useModelTabRoute';
import {
  getCustomizationJobListRoute,
  getEvaluationNewRoute,
  getFilesetRoute,
  getModelDetailRoute,
  getNewCustomizationFormRoute,
  getWorkspaceBaseModelsRoute,
  getWorkspaceCustomizationJobDetailsRoute,
  getWorkspaceNewDeploymentRoute,
} from '@studio/routes/utils';
import { useRequiredPathParams } from '@studio/util/hooks/useRequiredPathParams';
import type { FC } from 'react';
import { useNavigate, useParams } from 'react-router';

export interface ModelDetailRouteProps {
  parent?: ModelDetailParent;
}

export const ModelDetailRoute: FC<ModelDetailRouteProps> = ({ parent = 'fine-tuning' }) => {
  const workspace = useWorkspaceFromPath();
  const { modelName } = useRequiredPathParams([ROUTE_PARAMS.modelName]);
  const { [ROUTE_PARAMS.adapterName]: adapterName, [ROUTE_PARAMS.modelTab]: tabFromUrl } =
    useParams();
  const getTabRoute = useModelTabRoute();
  const navigate = useNavigate();

  // The catalog lists the `default` workspace's models too, so a catalog page falls back to it.
  const lineage = useModelLineage(workspace, modelName, adapterName, {
    fallbackWorkspace: parent === 'catalog' ? DEFAULT_NAMESPACE : undefined,
  });
  const { model, adapter, job, fileset } = lineage;
  const name = adapterName ?? modelName;

  const { job: jobDetails } = useCustomizationJob(job.workspace, job.jobName ?? '', {
    enabled: Boolean(job.jobName),
    refetchInterval: (query) => getJobRefetchInterval(query.state.data?.status),
  });

  useBreadcrumbs({
    items: [
      parent === 'catalog'
        ? { href: getWorkspaceBaseModelsRoute(workspace), slotLabel: 'Model Catalog' }
        : { href: getCustomizationJobListRoute(workspace), slotLabel: 'Fine-tuning' },
      ...(adapterName
        ? [
            {
              href: getModelDetailRoute(workspace, modelName, { tab: ModelDetailTab.Adapters }),
              slotLabel: modelName,
            },
          ]
        : []),
      { slotLabel: name },
    ],
  });

  // The job tabs stay visible but disabled while the lookup runs, and go away if there is no job.
  const hasJobTabs = job.isLoading || Boolean(job.jobName);
  // Adapters are usually trained on base models, but a full-weight fine-tune can carry its
  // own too. An adapter has none of its own.
  const hasAdaptersTab =
    !adapterName && Boolean(model && (isBaseModel(model) || model.adapters?.length));
  const tabs: DetailPageTab<ModelDetailTab>[] = [
    { value: ModelDetailTab.Details, label: 'Details' },
    ...(hasAdaptersTab ? [{ value: ModelDetailTab.Adapters, label: 'Adapters' }] : []),
    { value: ModelDetailTab.Evaluations, label: 'Evaluations' },
    { value: ModelDetailTab.Files, label: 'Files' },
    { value: ModelDetailTab.Deployment, label: 'Deployment' },
    ...(hasJobTabs
      ? [
          { value: ModelDetailTab.Training, label: 'Training', disabled: job.isLoading },
          { value: ModelDetailTab.Logs, label: 'Logs', disabled: job.isLoading },
        ]
      : []),
  ];

  const selectedTab = tabs.find((tab) => tab.value === tabFromUrl)?.value ?? ModelDetailTab.Details;

  // An adapter is named with the `model::adapter` encoding the wizard's picker
  // round-trips, so the run opens pre-set to the entity whose page this is.
  const runEvaluationRoute = getEvaluationNewRoute(workspace, {
    model: adapterName ? `${workspace}/${modelName}::${adapterName}` : `${workspace}/${modelName}`,
  });

  // The header shows these one tab at a time; from the palette they work from any tab.
  const loadedModel =
    lineage.isLoading || lineage.isError || lineage.isAdapterMissing ? undefined : model;
  const { baseDeployment } = lineage;
  const canDeploy =
    baseDeployment.kind === 'not-deployed' ||
    (baseDeployment.kind === 'not-serving' &&
      !(baseDeployment.deployment.status && LIVE_STATUSES.has(baseDeployment.deployment.status)));
  usePageCommands([
    {
      id: 'model.deploy',
      title:
        baseDeployment.kind === 'not-serving'
          ? 'Redeploy model'
          : adapterName
            ? 'Deploy base model'
            : 'Deploy model',
      keywords: ['deployment', 'serve', 'nim'],
      enabled: !!loadedModel && canDeploy,
      perform: () => {
        if (loadedModel) {
          navigate(
            getWorkspaceNewDeploymentRoute(loadedModel.workspace, {
              model: `${loadedModel.workspace}/${loadedModel.name}`,
            })
          );
        }
      },
    },
    {
      id: 'model.customize',
      title: 'Customize model',
      keywords: ['fine-tune', 'train', 'customization'],
      enabled:
        !!loadedModel &&
        parent === 'catalog' &&
        CUSTOMIZER_ENABLED &&
        canFineTuneModel(loadedModel),
      perform: () => {
        if (loadedModel) {
          navigate(
            getNewCustomizationFormRoute(workspace, {
              model: getURNFromNamedEntityRef(loadedModel),
            })
          );
        }
      },
    },
    {
      id: 'model.run-evaluation',
      title: 'Run evaluation',
      keywords: ['evaluate', 'eval', 'benchmark'],
      enabled: !!loadedModel,
      perform: () => navigate(runEvaluationRoute),
    },
    {
      id: 'model.open-fileset',
      title: 'Open fileset',
      keywords: ['files', 'weights'],
      enabled: !!loadedModel && !!fileset,
      perform: () => {
        if (fileset) {
          navigate(getFilesetRoute(fileset.workspace, `${fileset.workspace}/${fileset.name}`));
        }
      },
    },
    {
      id: 'model.open-job',
      title: 'Open job',
      keywords: ['training', 'customization', 'fine-tuning'],
      enabled: !!loadedModel && !!job.jobName,
      perform: () => {
        if (job.jobName) {
          navigate(getWorkspaceCustomizationJobDetailsRoute(job.workspace, job.jobName));
        }
      },
    },
  ]);

  if (lineage.isLoading) {
    return <Loading description="Loading model..." />;
  }

  if (lineage.isError || lineage.isAdapterMissing || !model) {
    return (
      <AccessibleTitle title={name}>
        <Stack padding="density-2xl">
          {lineage.isAdapterMissing ? (
            <ErrorMessage
              header="Adapter not found"
              message={`The model "${modelName}" has no adapter named "${adapterName}".`}
            />
          ) : (
            <ErrorMessage
              header="Model not found"
              message={`Couldn't load the model "${modelName}" in workspace "${workspace}".`}
            />
          )}
        </Stack>
      </AccessibleTitle>
    );
  }

  // What a run of this entity stores in `spec.target.name`. For an adapter that
  // is the composite the gateway resolves -- NOT its bare name, and not the
  // `model::adapter` the wizard's picker puts in a URL. `toInferenceModelName`
  // is the single definition of that value, shared with the submit path, so the
  // two cannot drift apart into a tab that silently lists nothing.
  const evaluatedName = toInferenceModelName(model, adapter);

  const finetuningType = adapter?.finetuning_type ?? model.finetuning_type;
  const tags = [
    finetuningType ? formatFinetuningType(finetuningType) : undefined,
    !adapter && model.base_model ? `Base: ${model.base_model}` : undefined,
  ].filter(Boolean);
  // The name code sends: workspace-qualified, and for an adapter the gateway's composite.
  const inferenceModelId = toInferenceModelEntityId(model, adapter);

  return (
    <AccessibleTitle title={`Model details for ${name}`}>
      <DetailPageLayout
        title={name}
        slotBadges={
          <>
            <CopyButton
              kind="tertiary"
              color="neutral"
              aria-label="Copy model name for inference"
              title={`Copy ${inferenceModelId}`}
              text={inferenceModelId}
            />
            {tags.map((tag) => (
              <Badge key={tag} kind="solid" color="gray">
                {tag}
              </Badge>
            ))}
            {adapter && (
              <Anchor kind="standalone" asChild>
                <Link to={getModelDetailRoute(workspace, model.name)}>
                  Base model: {model.name}
                </Link>
              </Anchor>
            )}
          </>
        }
        tabs={tabs}
        selectedTab={selectedTab}
        onTabChange={(tab) => navigate(getTabRoute(tab))}
        slotActions={
          <ModelDetailActions
            selectedTab={selectedTab}
            parent={parent}
            model={model}
            adapter={adapter}
            lineage={lineage}
            runEvaluationRoute={runEvaluationRoute}
          />
        }
      >
        <TabsContent
          value={ModelDetailTab.Details}
          // The whole view scrolls. A size container, so the sticky chat can match its height.
          className="min-h-0 flex-1 overflow-y-auto p-0 py-6 [container-type:size]"
        >
          <DetailsTab model={model} adapter={adapter} lineage={lineage} jobRecord={jobDetails} />
        </TabsContent>

        {hasAdaptersTab && (
          <TabsContent
            value={ModelDetailTab.Adapters}
            className="flex min-h-0 flex-1 flex-col items-stretch overflow-y-auto p-0 pt-6"
          >
            <AdaptersTab model={model} />
          </TabsContent>
        )}

        <TabsContent
          value={ModelDetailTab.Evaluations}
          className="min-h-0 flex-1 overflow-y-auto p-0 pt-6"
        >
          <EvaluationResultsDataView
            targetModelName={evaluatedName}
            onCreate={() => navigate(runEvaluationRoute)}
          />
        </TabsContent>

        <TabsContent
          value={ModelDetailTab.Files}
          className="flex min-h-0 flex-1 flex-col items-stretch overflow-y-auto p-0 pt-6"
        >
          <FilesTab fileset={fileset} />
        </TabsContent>

        <TabsContent
          value={ModelDetailTab.Deployment}
          className="flex min-h-0 flex-1 flex-col items-stretch overflow-y-auto p-0 pt-6"
        >
          <DeploymentTab model={model} adapter={adapter} deployment={lineage.baseDeployment} />
        </TabsContent>

        {job.jobName && (
          <>
            <TabsContent
              value={ModelDetailTab.Training}
              className="min-h-0 flex-1 overflow-y-auto p-0 pt-6 pr-density-md"
            >
              <Stack className="w-full">
                <CustomizationOverview
                  customizationJobName={job.jobName}
                  workspace={job.workspace}
                />
              </Stack>
            </TabsContent>
            <TabsContent value={ModelDetailTab.Logs} className="flex min-h-0 flex-1 p-0 pt-6">
              <LogsTab
                customizationJobName={job.jobName}
                workspace={job.workspace}
                jobStatus={jobDetails?.status}
              />
            </TabsContent>
          </>
        )}
      </DetailPageLayout>
    </AccessibleTitle>
  );
};
