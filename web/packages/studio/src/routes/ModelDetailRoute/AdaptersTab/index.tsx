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
import { formatFinetuningType } from '@nemo/common/src/utils/formatters';
import {
  getModelsGetModelQueryKey,
  getModelsListModelsQueryKey,
  useModelsDeleteModelAdapter,
} from '@nemo/sdk/generated/platform/models';
import type { Adapter, ModelEntity } from '@nemo/sdk/generated/platform/schema';
import { Block, Text } from '@nvidia/foundations-react-core';
import { getDeployAction } from '@studio/components/dataViews/CustomModelsDataView/deployAction';
import { DeploymentStatusBadge } from '@studio/components/dataViews/CustomModelsDataView/DeploymentStatusBadge';
import { DELETE_ADAPTER_DESCRIPTION } from '@studio/constants/models';
import { useCustomizationJobsForModels } from '@studio/hooks/useCustomizationJobsForModels';
import { useModelDeploymentStatuses } from '@studio/hooks/useModelDeploymentStatuses';
import { EmptyAdapters } from '@studio/routes/ModelDetailRoute/AdaptersTab/EmptyAdapters';
import {
  getModelDetailRoute,
  getWorkspaceCustomizationJobDetailsRoute,
} from '@studio/routes/utils';
import { useQueryClient } from '@tanstack/react-query';
import { type ComponentProps, type FC, useCallback, useMemo, useState } from 'react';
import { useNavigate } from 'react-router';

type MakeColumns = NonNullable<ComponentProps<typeof DataView.Root<Adapter>>['makeColumns']>;

export interface AdaptersTabProps {
  model: ModelEntity;
}

const byNewest = (a: Adapter, b: Adapter) => (b.created_at ?? '').localeCompare(a.created_at ?? '');

/** The adapters trained on a base model, with the same row actions as the fine-tuning list. */
export const AdaptersTab: FC<AdaptersTabProps> = ({ model }) => {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { workspace, name: modelName } = model;
  const [adapterToDelete, setAdapterToDelete] = useState<string | null>(null);
  const { mutateAsync: deleteAdapter } = useModelsDeleteModelAdapter();
  const dataViewState = useStudioDataViewState({ columnPinning: { right: ['row-actions'] } });

  // Memoized: the status and job lookups key their queries on these arrays.
  const adapters = useMemo(() => [...(model.adapters ?? [])].sort(byNewest), [model.adapters]);
  const statusTargets = useMemo(
    () => adapters.map((adapter) => ({ key: adapter.name, model, adapter })),
    [adapters, model]
  );
  const adapterNames = useMemo(() => adapters.map((adapter) => adapter.name), [adapters]);
  // The data view paginates manually, so it shows only the rows it is given.
  const { pageIndex, pageSize } = dataViewState.pagination.state;
  const pageOfAdapters = adapters.slice(pageIndex * pageSize, (pageIndex + 1) * pageSize);
  const deploymentStatuses = useModelDeploymentStatuses(statusTargets);
  const { jobsByOutputName } = useCustomizationJobsForModels(workspace, adapterNames);

  const handleDelete = async () => {
    if (!adapterToDelete) {
      return false;
    }
    await deleteAdapter({ workspace, modelName, adapter: adapterToDelete });
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: getModelsListModelsQueryKey(workspace, {}) }),
      queryClient.invalidateQueries({ queryKey: getModelsGetModelQueryKey(workspace, modelName) }),
    ]);
    return true;
  };

  const makeColumns = useCallback<MakeColumns>(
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
        cell: ({ row }) => formatFinetuningType(row.original.finetuning_type),
      }),
      accessor('lora_config', {
        id: 'rank',
        header: 'Rank',
        enableSorting: false,
        size: 80,
        cell: ({ row }) => row.original.lora_config?.rank ?? '-',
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
                {
                  label: 'Model details',
                  onSelect: () =>
                    navigate(
                      getModelDetailRoute(workspace, modelName, { adapterName: adapter.name })
                    ),
                },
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
                onSelect: () => setAdapterToDelete(adapter.name),
              }}
            />
          );
        },
      }),
    ],
    [deploymentStatuses, jobsByOutputName, model, modelName, navigate, workspace]
  );

  return (
    <Block className="flex min-h-0 flex-1 flex-col">
      <StudioDataView<Adapter>
        dataViewState={dataViewState}
        makeColumns={makeColumns}
        onRowClick={(adapter) =>
          navigate(getModelDetailRoute(workspace, modelName, { adapterName: adapter.name }))
        }
        attributes={{
          DataViewRoot: { data: pageOfAdapters, totalCount: adapters.length },
          DataViewTableContent: { renderEmptyState: () => <EmptyAdapters model={model} /> },
        }}
      />
      {adapterToDelete && (
        <DeleteConfirmationModal
          open
          entity="adapter"
          ids={[adapterToDelete]}
          description={DELETE_ADAPTER_DESCRIPTION}
          onDelete={handleDelete}
          onClose={() => setAdapterToDelete(null)}
        />
      )}
    </Block>
  );
};
