// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ExpandableMessage } from '@nemo/common/src/components/ExpandableMessage';
import { RelativeTime } from '@nemo/common/src/components/RelativeTime';
import { StatusBadge } from '@nemo/common/src/components/StatusBadge';
import { getPartsFromReference } from '@nemo/common/src/namedEntity';
import { isBaseModel } from '@nemo/common/src/utils/models';
import type { Adapter, ModelEntity } from '@nemo/sdk/generated/platform/schema';
import { Anchor, Block, Flex, Stack, Text } from '@nvidia/foundations-react-core';
import { DeploymentStatusBadge } from '@studio/components/dataViews/CustomModelsDataView/DeploymentStatusBadge';
import type { ModelLineage } from '@studio/hooks/useModelLineage';
import { ChatCodeTabs } from '@studio/routes/ModelDetailRoute/chat/ChatCodeTabs';
import { ModelDetailTab } from '@studio/routes/ModelDetailRoute/constants';
import { CapabilityTags } from '@studio/routes/ModelDetailRoute/DetailsTab/CapabilitiesSection';
import { getCapabilityRows } from '@studio/routes/ModelDetailRoute/DetailsTab/capabilityRows';
import {
  getAdapterFields,
  getAdapterProvenanceFields,
  getAdapterTiles,
  getArchitectureFields,
  getArchitectureTiles,
  getFinetuningFields,
  getModelIdentityFields,
  getModelProvenanceFields,
  getModelTiles,
  getModelTrailingFields,
  type DetailTile,
} from '@studio/routes/ModelDetailRoute/DetailsTab/fields';
import { CopyableValue } from '@studio/routes/ModelDetailRoute/DetailsTab/layout/CopyableValue';
import { DetailKVSection } from '@studio/routes/ModelDetailRoute/DetailsTab/layout/DetailKVSection';
import {
  fieldsToRows,
  type DetailRow,
} from '@studio/routes/ModelDetailRoute/DetailsTab/layout/rows';
import { getDeploymentCard } from '@studio/routes/ModelDetailRoute/DetailsTab/LineageSection/getDeploymentCard';
import { useModelTabRoute } from '@studio/routes/ModelDetailRoute/useModelTabRoute';
import { getModelDetailRoute } from '@studio/routes/utils';
import type { CustomizationJob } from '@studio/util/customizationBackend';
import type { FC } from 'react';
import { Link } from 'react-router';

export interface DetailsTabProps {
  model: ModelEntity;
  adapter: Adapter | null;
  lineage: ModelLineage;
  /** The training job, once fetched, for its status and start time. */
  jobRecord?: CustomizationJob;
}

const tilesToRows = (tiles: DetailTile[]): DetailRow[] =>
  tiles.map((tile) => ({
    label: tile.label,
    value: tile.trailingLabel ? `${tile.value} ${tile.trailingLabel}` : tile.value,
  }));

const asLink = (to: string | undefined, children: string) =>
  to ? (
    <Anchor kind="standalone" asChild>
      <Link to={to} className="break-all">
        {children}
      </Link>
    </Anchor>
  ) : (
    <span className="break-all">{children}</span>
  );

/** Model details as key-value sections on the left, with the model's chat on the right. */
export const DetailsTab: FC<DetailsTabProps> = ({ model, adapter, lineage, jobRecord }) => {
  const getTabRoute = useModelTabRoute();
  const workspace = model.workspace;
  const showJob = Boolean(adapter) || !isBaseModel(model);
  const deploymentCard = getDeploymentCard(lineage.deployment, Boolean(adapter));
  const isBase = !adapter && isBaseModel(model);

  const baseParts = !adapter && model.base_model ? getPartsFromReference(model.base_model) : null;
  const baseModelLink = adapter
    ? getModelDetailRoute(workspace, model.name)
    : baseParts?.name
      ? getModelDetailRoute(baseParts.workspace || workspace, baseParts.name)
      : undefined;
  const baseRef = adapter ? model.name : model.base_model;

  const lineageRows: DetailRow[] = [
    ...(baseRef
      ? [
          {
            label: adapter ? 'Base Model' : 'Fine-tuned From',
            value: asLink(baseModelLink, baseRef),
          },
        ]
      : []),
    ...(showJob
      ? [
          {
            label: 'Training Job',
            value: lineage.job.isLoading ? (
              'Loading…'
            ) : (
              <Flex align="center" gap="density-sm" wrap="wrap">
                {asLink(
                  lineage.job.jobName ? getTabRoute(ModelDetailTab.Training) : undefined,
                  lineage.job.jobName ?? 'Not found'
                )}
                {jobRecord?.status && <StatusBadge status={jobRecord.status} />}
                {jobRecord?.created_at && (
                  <Text kind="body/regular/sm" className="text-secondary">
                    <RelativeTime datetime={jobRecord.created_at} />
                  </Text>
                )}
              </Flex>
            ),
          },
        ]
      : []),
    {
      label: 'Deployment',
      value: (
        <Flex align="center" gap="density-sm" wrap="wrap">
          {asLink(
            deploymentCard.to ?? getTabRoute(ModelDetailTab.Deployment),
            deploymentCard.value
          )}
          <DeploymentStatusBadge state={lineage.deployment} isAdapter={Boolean(adapter)} />
        </Flex>
      ),
    },
    ...fieldsToRows(
      adapter ? getAdapterProvenanceFields(adapter) : getModelProvenanceFields(model)
    ),
  ];

  const description = (adapter ?? model).description;
  const hasTags = !adapter && Boolean(model.metadata?.capabilities?.length);
  const specificationRows: DetailRow[] = adapter
    ? [...tilesToRows(getAdapterTiles(adapter)), ...fieldsToRows(getAdapterFields(adapter))]
    : [
        ...fieldsToRows(getModelIdentityFields(model)),
        ...tilesToRows(getModelTiles(model)),
        ...getCapabilityRows(model),
        ...fieldsToRows(getModelTrailingFields(model)),
      ];

  const specifications = (
    <DetailKVSection
      title="Specifications"
      rows={specificationRows}
      slotStart={
        description || hasTags ? (
          <Stack gap="density-md">
            {description && (
              <ExpandableMessage
                message={description}
                characterLimit={180}
                attributes={{ Text: { kind: 'body/regular/md' } }}
              />
            )}
            {!adapter && <CapabilityTags model={model} />}
          </Stack>
        ) : undefined
      }
    />
  );
  const inference = model.api_endpoint && (
    <DetailKVSection
      title="Inference"
      rows={[
        ...(model.api_endpoint.url
          ? [
              {
                label: 'API Endpoint',
                value: <CopyableValue value={model.api_endpoint.url} label="API endpoint" />,
              },
            ]
          : []),
        ...(model.api_endpoint.model_id
          ? [
              {
                label: 'Model ID',
                value: <CopyableValue value={model.api_endpoint.model_id} label="model ID" />,
              },
            ]
          : []),
      ]}
    />
  );
  const lineageSection = <DetailKVSection title="Lineage" rows={lineageRows} />;
  const finetuning = isBase && (
    <DetailKVSection
      title="Fine-tuning"
      collapsible
      rows={fieldsToRows(getFinetuningFields(model))}
    />
  );
  const architecture = !adapter && model.spec && (
    <DetailKVSection
      title="Architecture"
      collapsible
      rows={[
        ...tilesToRows(getArchitectureTiles(model.spec)),
        ...fieldsToRows(getArchitectureFields(model.spec)),
      ]}
    />
  );

  return (
    <Flex gap="density-2xl" className="w-full items-start">
      <Stack
        gap="0"
        // Hairlines separate the sections, not the rows within them. The page scrolls, not this.
        className="hidden w-90 shrink-0 divide-y divide-base lg:flex [&>*]:py-density-xl [&>*:first-child]:pt-0"
      >
        {specifications}
        {inference}
        {lineageSection}
        {finetuning}
        {architecture}
      </Stack>
      <Block
        // Stays in view while the sidebar scrolls, as tall as the visible page (100cqh is the
        // scrolling Details tab's height).
        className="sticky top-0 h-[100cqh] min-w-0 flex-1 overflow-hidden rounded-xl border border-base bg-surface-raised"
      >
        <ChatCodeTabs
          // The chat starts over on another model or adapter.
          key={`${model.workspace}/${model.name}:${adapter?.name ?? ''}`}
          model={model}
          adapter={adapter}
        />
      </Block>
    </Flex>
  );
};
