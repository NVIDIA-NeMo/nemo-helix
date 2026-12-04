// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type * as DataView from '@nemo/common/src/components/DataView/internal';
import {
  ROW_ACTIONS_COLUMN_SIZE,
  StudioDataView,
} from '@nemo/common/src/components/DataView/StudioDataView';
import { DeleteConfirmationModal } from '@nemo/common/src/components/DeleteConfirmationModal';
import { QuickActionsMenuRoot } from '@nemo/common/src/components/QuickActionsMenu/QuickActionsMenuRoot';
import { RelativeTime } from '@nemo/common/src/components/RelativeTime';
import { useStudioDataViewState } from '@nemo/common/src/hooks/useStudioDataViewState';
import { getURNFromNamedEntityRef } from '@nemo/common/src/namedEntity';
import { formatFinetuningType } from '@nemo/common/src/utils/formatters';
import {
  getModelsGetModelQueryKey,
  getModelsListModelsQueryKey,
  useModelsDeleteModelAdapter,
} from '@nemo/sdk/generated/platform/models';
import type { Adapter, ModelEntity } from '@nemo/sdk/generated/platform/schema';
import { Anchor, Block, Stack, Text } from '@nvidia/foundations-react-core';
import { queryClient } from '@studio/api/queryClient';
import { getDeployAction } from '@studio/components/dataViews/CustomModelsDataView/deployAction';
import { DeploymentStatusBadge } from '@studio/components/dataViews/CustomModelsDataView/DeploymentStatusBadge';
import { DELETE_ADAPTER_DESCRIPTION } from '@studio/constants/models';
import { useCustomizationJobsForModels } from '@studio/hooks/useCustomizationJobsForModels';
import { canFineTuneModel } from '@studio/hooks/useModelCustomizationEligibility';
import { useModelDeploymentStatuses } from '@studio/hooks/useModelDeploymentStatuses';
import {
  getModelDetailRoute,
  getNewCustomizationFormRoute,
  getWorkspaceCustomizationJobDetailsRoute,
} from '@studio/routes/utils';
import { type ComponentProps, type FC, useCallback, useMemo, useState } from 'react';
import { Link, useNavigate } from 'react-router';

export interface AdaptersTabProps {
  model: ModelEntity;
}

const byNewest = (a: Adapter, b: Adapter) => (b.created_at ?? '').localeCompare(a.created_at ?? '');

/** Why a model has no adapters, and what to do about it. */
const EmptyAdapters: FC<{ model: ModelEntity }> = ({ model }) => {
  const canFineTune = canFineTuneModel(model);
  return (
    <Stack align="center" gap="density-sm" className="px-density-xl py-density-3xl text-center">
      <Text kind="title/xs">
        {canFineTune ? 'No adapters yet' : "This model doesn't support adapters"}
      </Text>
      <Text kind="body/regular/md" className="text-secondary max-w-prose">
        {canFineTune ? (
          <>
            Adapters are created by LoRA fine-tuning. Fine-tune this model to add one.{' '}
            <Anchor kind="standalone" asChild>
              <Link
                to={getNewCustomizationFormRoute(model.workspace, {
                  model: getURNFromNamedEntityRef(model),
                })}
              >
                Start fine-tuning
              </Link>
            </Anchor>
          </>
        ) : (
          'It has no base weights registered, so it can’t be fine-tuned and no adapters can be trained on it.'
        )}
      </Text>
    </Stack>
  );
};

/** The adapters trained on a base model, with the same row actions as the fine-tuning list. */
export const AdaptersTab: FC<AdaptersTabProps> = ({ model }) => {
  const navigate = useNavigate();
  const workspace = model.workspace;
  const [deleteTarget, setDeleteTarget] = useState<string | null>(null);
  const { mutateAsync: deleteAdapter } = useModelsDeleteModelAdapter();

  const dataViewState = useStudioDataViewState({
    defaultSort: [{ id: 'created_at', desc: true }],
    columnPinning: { right: ['row-actions'] },
  });

  const adapters = useMemo(() => [...(model.adapters ?? [])].sort(byNewest), [model.adapters]);

  const statusTargets = useMemo(
    () => adapters.map((adapter) => ({ key: adapter.name, model, adapter })),
    [adapters, model]
  );
  const deploymentStatuses = useModelDeploymentStatuses(statusTargets);
  const adapterNames = useMemo(() => adapters.map((adapter) => adapter.name), [adapters]);
  const { jobsByOutputName } = useCustomizationJobsForModels(workspace, adapterNames);

  const openAdapter = useCallback(
    (adapter: Adapter) =>
      navigate(getModelDetailRoute(workspace, model.name, { adapterName: adapter.name })),
    [navigate, workspace, model.name]
  );

  const handleDelete = async () => {
    if (!deleteTarget) return false;
    await deleteAdapter({ workspace, modelName: model.name, adapter: deleteTarget });
    queryClient.invalidateQueries({ queryKey: getModelsListModelsQueryKey(workspace, {}) });
    queryClient.invalidateQueries({ queryKey: getModelsGetModelQueryKey(workspace, model.name) });
    return true;
  };

  const makeColumns: ComponentProps<typeof DataView.Root<Adapter>>['makeColumns'] = useCallback<
    NonNullable<ComponentProps<typeof DataView.Root<Adapter>>['makeColumns']>
  >(
    ({ accessor }, { rowActionsColumn }) => [
      accessor('name', {
        header: 'Name',
        enableSorting: false,
        cell: ({ row }) => <Text className="truncate">{row.original.name}</Text>,
      }),
      accessor('finetuning_type', {
        header: 'Type',
        enableSorting: false,
        size: 120,
        cell: ({ row }) => <Text>{formatFinetuningType(row.original.finetuning_type)}</Text>,
      }),
      accessor('lora_config', {
        id: 'rank',
        header: 'Rank',
        enableSorting: false,
        size: 80,
        cell: ({ row }) => <Text>{row.original.lora_config?.rank ?? '-'}</Text>,
      }),
      accessor('name', {
        id: 'deployment-status',
        header: 'Status',
        enableSorting: false,
        size: 150,
        cell: ({ row }) => (
          <DeploymentStatusBadge state={deploymentStatuses.get(row.original.name)} isAdapter />
        ),
      }),
      accessor('created_at', {
        id: 'created_at',
        header: 'Created',
        enableSorting: false,
        size: 150,
        cell: ({ row }) =>
          row.original.created_at ? <RelativeTime datetime={row.original.created_at} /> : null,
      }),
      rowActionsColumn({
        size: ROW_ACTIONS_COLUMN_SIZE,
        enableResizing: false,
        cell: ({ row: { original: adapter } }) => {
          const deployAction = getDeployAction(deploymentStatuses.get(adapter.name), model);
          const jobName = jobsByOutputName.get(adapter.name);
          return (
            <QuickActionsMenuRoot
              actions={[
                { label: 'Model details', onSelect: () => openAdapter(adapter) },
                ...(jobName
                  ? [
                      {
                        label: 'Job details',
                        onSelect: () =>
                          navigate(getWorkspaceCustomizationJobDetailsRoute(workspace, jobName)),
                      },
                    ]
                  : []),
                ...(deployAction
                  ? [{ label: deployAction.label, onSelect: () => navigate(deployAction.href) }]
                  : []),
              ]}
              deleteAction={{
                label: 'Delete Adapter',
                onSelect: () => setDeleteTarget(adapter.name),
              }}
            />
          );
        },
      }),
    ],
    [deploymentStatuses, jobsByOutputName, model, navigate, openAdapter, workspace]
  );

  return (
    <Block className="flex min-h-0 flex-1 flex-col">
      <StudioDataView<Adapter>
        dataViewState={dataViewState}
        makeColumns={makeColumns}
        onRowClick={openAdapter}
        attributes={{
          DataViewRoot: { data: adapters, totalCount: adapters.length },
          DataViewTableContent: { renderEmptyState: () => <EmptyAdapters model={model} /> },
        }}
      />
      {deleteTarget && (
        <DeleteConfirmationModal
          open
          entity="adapter"
          ids={[deleteTarget]}
          description={DELETE_ADAPTER_DESCRIPTION}
          onDelete={handleDelete}
          onClose={() => setDeleteTarget(null)}
        />
      )}
    </Block>
  );
};
