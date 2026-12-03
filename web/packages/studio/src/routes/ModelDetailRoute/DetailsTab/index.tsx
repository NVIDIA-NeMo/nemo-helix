// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ExpandableMessage } from '@nemo/common/src/components/ExpandableMessage';
import { RelativeTime } from '@nemo/common/src/components/RelativeTime';
import { StatusBadge } from '@nemo/common/src/components/StatusBadge';
import { formatFinetuningType } from '@nemo/common/src/utils/formatters';
import { isBaseModel } from '@nemo/common/src/utils/models';
import type { Adapter, ModelEntity } from '@nemo/sdk/generated/platform/schema';
import { Block, Flex, Stack, Text } from '@nvidia/foundations-react-core';
import { DeploymentStatusBadge } from '@studio/components/dataViews/CustomModelsDataView/DeploymentStatusBadge';
import type { ModelLineage } from '@studio/hooks/useModelLineage';
import { ChatCodeTabs } from '@studio/routes/ModelDetailRoute/chat/ChatCodeTabs';
import { ModelDetailTab } from '@studio/routes/ModelDetailRoute/constants';
import {
  CapabilitiesSection,
  CapabilityTags,
} from '@studio/routes/ModelDetailRoute/DetailsTab/CapabilitiesSection';
import {
  getAdapterFields,
  getAdapterTiles,
  getArchitectureFields,
  getArchitectureTiles,
  getModelFields,
  getModelTiles,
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
import { getFilesetRoute, getModelDetailRoute } from '@studio/routes/utils';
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

const LinkValue: FC<{ to?: string; children: string }> = ({ to, children }) =>
  to ? (
    <Link to={to} className="break-all underline-offset-2 hover:underline">
      {children}
    </Link>
  ) : (
    <span className="break-all">{children}</span>
  );

/** Model details as key-value sections on the left, with the model's chat on the right. */
export const DetailsTab: FC<DetailsTabProps> = ({ model, adapter, lineage, jobRecord }) => {
  const getTabRoute = useModelTabRoute();
  const workspace = model.workspace;
  const adapters = model.adapters ?? [];
  const showJob = Boolean(adapter) || !isBaseModel(model);
  const deploymentCard = getDeploymentCard(lineage.deployment, Boolean(adapter));
  const baseRef = adapter ? model.name : model.base_model;

  const lineageRows: DetailRow[] = [
    ...(baseRef
      ? [
          {
            label: adapter ? 'Base Model' : 'Fine-tuned From',
            value: (
              <LinkValue to={adapter ? getModelDetailRoute(workspace, model.name) : undefined}>
                {baseRef}
              </LinkValue>
            ),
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
                <LinkValue
                  to={lineage.job.jobName ? getTabRoute(ModelDetailTab.Training) : undefined}
                >
                  {lineage.job.jobName ?? 'Not found'}
                </LinkValue>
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
      label: 'Files',
      value: (
        <LinkValue
          to={
            lineage.fileset
              ? getFilesetRoute(
                  lineage.fileset.workspace,
                  `${lineage.fileset.workspace}/${lineage.fileset.name}`
                )
              : undefined
          }
        >
          {lineage.fileset?.name ?? 'None'}
        </LinkValue>
      ),
    },
    {
      label: 'Deployment',
      value: (
        <Flex align="center" gap="density-sm" wrap="wrap">
          <LinkValue to={getTabRoute(ModelDetailTab.Deployment)}>{deploymentCard.value}</LinkValue>
          <DeploymentStatusBadge state={lineage.deployment} isAdapter={Boolean(adapter)} />
        </Flex>
      ),
    },
  ];

  const description = (adapter ?? model).description;
  const modelRows = [...tilesToRows(getModelTiles(model)), ...fieldsToRows(getModelFields(model))];
  const specificationRows = adapter
    ? [...tilesToRows(getAdapterTiles(adapter)), ...fieldsToRows(getAdapterFields(adapter))]
    : modelRows;
  const hasTags = Boolean(model.metadata?.capabilities?.length);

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
            <CapabilityTags model={model} />
          </Stack>
        ) : undefined
      }
    />
  );
  const baseModel = adapter && <DetailKVSection title="Base Model" rows={modelRows} collapsible />;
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
  const architecture = model.spec && (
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
    <Flex gap="density-2xl" className="h-full min-h-0 w-full">
      <Stack
        gap="0"
        // Hairlines separate the sections, not the rows within them.
        className="hidden h-full w-90 shrink-0 divide-y divide-base overflow-x-hidden overflow-y-auto lg:flex [&>*]:py-density-xl [&>*:first-child]:pt-0"
      >
        {specifications}
        <CapabilitiesSection model={model} />
        {baseModel}
        {inference}
        {lineageSection}
        {architecture}
        {!adapter && adapters.length > 0 && (
          <DetailKVSection
            title={`Adapters (${adapters.length})`}
            rows={adapters.map((item) => ({
              label: item.name,
              value: (
                <LinkValue
                  to={getModelDetailRoute(workspace, model.name, { adapterName: item.name })}
                >
                  {formatFinetuningType(item.finetuning_type)}
                </LinkValue>
              ),
            }))}
          />
        )}
      </Stack>
      <Block className="h-full min-w-0 flex-1 overflow-hidden rounded-xl border border-base bg-surface-raised">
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
