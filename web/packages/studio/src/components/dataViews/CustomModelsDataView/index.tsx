// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type * as DataView from '@nemo/common/src/components/DataView';
import { DeleteConfirmationModal } from '@nemo/common/src/components/DeleteConfirmationModal';
import { DisabledReasonTooltip } from '@nemo/common/src/components/DisabledReasonTooltip';
import { EntityEmptyState } from '@nemo/common/src/components/EntityEmptyState';
import { ErrorMessage } from '@nemo/common/src/components/ErrorMessage';
import { Link } from '@nemo/common/src/components/PrefetchLink';
import {
  type QuickActionItem,
  QuickActionsMenuRoot,
} from '@nemo/common/src/components/QuickActionsMenu/QuickActionsMenuRoot';
import { RelativeTime } from '@nemo/common/src/components/RelativeTime';
import {
  ROW_ACTIONS_COLUMN_SIZE,
  ROW_SELECTION_COLUMN_SIZE,
  StudioDataView,
} from '@nemo/common/src/components/StudioDataView';
import { customFilter } from '@nemo/common/src/components/StudioDataView/utils/customFilter';
import { dateTimeFilter } from '@nemo/common/src/components/StudioDataView/utils/dateTimeFilter';
import { useStudioDataViewState } from '@nemo/common/src/hooks/useStudioDataViewState';
import { getSortParam } from '@nemo/common/src/utils/query';
import { Trash } from '@nemo/icons/icons';
import {
  getModelsListModelsQueryKey,
  useModelsDeleteModel,
  useModelsDeleteModelAdapter,
  useModelsListModels,
} from '@nemo/sdk/generated/platform/models';
import type {
  Adapter,
  DatetimeFilter,
  FinetuningType,
  ModelEntity,
  ModelEntitySortField,
  ModelsListModelsParams,
} from '@nemo/sdk/generated/platform/schema';
import { Anchor, Button, Text } from '@nvidia/foundations-react-core';
import { queryClient } from '@studio/api/queryClient';
import {
  DEFAULT_CUSTOM_MODELS_FILTER,
  FINETUNING_TYPE_FILTER_OPTIONS,
  HAS_ADAPTERS,
  toFinetuningTypeFilterState,
  toSelectedFinetuningTypes,
} from '@studio/components/dataViews/CustomModelsDataView/constants';
import { getDeployAction } from '@studio/components/dataViews/CustomModelsDataView/deployAction';
import { DeploymentStatusBadge } from '@studio/components/dataViews/CustomModelsDataView/DeploymentStatusBadge';
import { FinetuningTypeFilterField } from '@studio/components/dataViews/CustomModelsDataView/FinetuningTypeFilterField';
import { KindTag } from '@studio/components/dataViews/CustomModelsDataView/KindTag';
import { BaseModelSearchFilterField } from '@studio/components/FilterFields';
import type { ModelPanelTab } from '@studio/components/sidePanels/ModelPanels/ModelPanel/constants';
import { DELETE_ADAPTER_DESCRIPTION, DELETE_MODEL_DESCRIPTION } from '@studio/constants/models';
import { useCustomizationJobsForModels } from '@studio/hooks/useCustomizationJobsForModels';
import { useModelDeploymentStatuses } from '@studio/hooks/useModelDeploymentStatuses';
import { ModelDetailTab } from '@studio/routes/ModelDetailRoute/constants';
import {
  getNewCustomizationJobRoute,
  getWorkspaceCustomizationJobDetailsRoute,
} from '@studio/routes/utils';
import { keepPreviousData } from '@tanstack/react-query';
import { type ComponentProps, type FC, useCallback, useMemo, useState } from 'react';
import { useNavigate } from 'react-router';

type SearchQuery = Record<string, unknown>;

interface CustomModelsFilterParams {
  name?: string;
  base_model?: string;
  finetuning_type?: string[];
  created_at?: DatetimeFilter;
  updated_at?: DatetimeFilter;
}

function buildCustomModelsFilter(fields: CustomModelsFilterParams): string | undefined {
  const conditions: SearchQuery[] = [];
  const { name, base_model, finetuning_type, created_at, updated_at } = fields;

  if (base_model) {
    conditions.push({
      $or: [
        { 'data.base_model': { $eq: base_model } },
        { $and: [{ name: { $eq: base_model } }, HAS_ADAPTERS] },
      ],
    });
  }

  if (finetuning_type?.length) {
    const byType = { 'data.finetuning_type': { $in: finetuning_type } };
    // LoRA runs attach adapters to the base model rather than creating a new model entity.
    conditions.push(finetuning_type.includes('lora') ? { $or: [byType, HAS_ADAPTERS] } : byType);
  }

  if (!base_model && !finetuning_type?.length) {
    conditions.push(DEFAULT_CUSTOM_MODELS_FILTER);
  }

  if (name?.trim()) {
    conditions.push({ name: { $like: name.trim() } });
  }

  if (created_at) {
    conditions.push({ created_at });
  }

  if (updated_at) {
    conditions.push({ updated_at });
  }

  if (conditions.length === 0) {
    return undefined;
  }
  const query = conditions.length === 1 ? conditions[0] : { $and: conditions };
  return JSON.stringify(query);
}

export interface CustomModelsDataViewProps {
  workspace: string;
  placeholderComponent?: React.ReactNode;
  onRowClick?: (model: ModelEntity, tab: ModelPanelTab, adapter?: Adapter) => void;
  /** The page a model's row opens; hovering or focusing the row starts loading its code. */
  getModelHref?: (model: ModelEntity, tab: ModelPanelTab, adapter?: Adapter) => string;
}

type ModelTableRow = ModelEntity & {
  subRows?: ModelTableRow[];
  _parentModel?: ModelEntity;
};

export const CustomModelsDataView: FC<CustomModelsDataViewProps> = ({
  workspace,
  placeholderComponent,
  onRowClick,
  getModelHref,
}) => {
  const [deleteTarget, setDeleteTarget] = useState<
    | { kind: 'model'; name: string }
    | { kind: 'adapter'; adapterName: string; modelName: string }
    | null
  >(null);
  const navigate = useNavigate();
  const { mutateAsync: deleteModel } = useModelsDeleteModel();
  const { mutateAsync: deleteAdapter } = useModelsDeleteModelAdapter();

  const dataViewState = useStudioDataViewState({
    defaultSort: [{ id: 'created_at', desc: true }],
    columnPinning: {
      left: ['row-expansion', 'row-selection'],
      right: ['row-actions'],
    },
    columnVisibility: { updated_at: false },
    expansion: true,
  });

  const filterQuery = useMemo(() => {
    const filterMap = new Map(dataViewState.columnFiltering.state.map((f) => [f.id, f.value]));
    return buildCustomModelsFilter({
      name: dataViewState.searchBar.state || undefined,
      base_model: filterMap.get('base_model') as string | undefined,
      finetuning_type: toSelectedFinetuningTypes(filterMap.get('finetuning_type')),
      created_at: filterMap.get('created_at') as DatetimeFilter | undefined,
      updated_at: filterMap.get('updated_at') as DatetimeFilter | undefined,
    });
  }, [dataViewState.searchBar.state, dataViewState.columnFiltering.state]);

  const {
    data: modelsResponse,
    refetch,
    isLoading,
    isError,
  } = useModelsListModels(
    workspace,
    {
      sort: getSortParam(dataViewState.sorting.state) as ModelEntitySortField,
      page: dataViewState.pagination.state.pageIndex + 1,
      page_size: dataViewState.pagination.state.pageSize,
      filter: filterQuery as unknown as ModelsListModelsParams['filter'],
    },
    {
      query: {
        placeholderData: keepPreviousData,
        staleTime: 0,
        refetchOnWindowFocus: true,
      },
    }
  );

  const tableData = useMemo<ModelTableRow[]>(() => {
    const models = modelsResponse?.data || [];
    return models.map((model) => ({
      ...model,
      subRows: model.adapters?.length
        ? model.adapters.map<ModelTableRow>((adapter) => ({
            ...model,
            id: `${model.id}:adapter:${adapter.name}`,
            name: adapter.name,
            finetuning_type: adapter.finetuning_type,
            created_at: adapter.created_at ?? model.created_at,
            adapters: undefined,
            _parentModel: model,
            subRows: undefined,
          }))
        : undefined,
    }));
  }, [modelsResponse?.data]);

  const adapterMap = useMemo(() => {
    const map = new Map<string, Map<string, Adapter>>();
    for (const model of modelsResponse?.data ?? []) {
      if (model.adapters?.length) {
        map.set(model.id, new Map(model.adapters.map((a) => [a.name, a])));
      }
    }
    return map;
  }, [modelsResponse?.data]);

  /**
   * Every visible row's output name. A top-level row carries the model's own name; an
   * adapter sub-row carries the adapter's, which is what a LoRA run records as its
   * output -- so one flat list of `row.name` covers both kinds.
   */
  const outputNames = useMemo(
    () => tableData.flatMap((row) => [row.name, ...(row.subRows ?? []).map((sub) => sub.name)]),
    [tableData]
  );
  const { jobsByOutputName } = useCustomizationJobsForModels(workspace, outputNames);

  /**
   * Resolved once for the whole table: the row-actions menu is a plain callback
   * and may not call hooks, so the badge and the Deploy action have to read the
   * same precomputed answer rather than resolving separately.
   */
  const statusTargets = useMemo(
    () =>
      tableData.flatMap((row) => [
        { key: row.id, model: row as ModelEntity },
        ...(row.subRows ?? []).map((subRow) => ({
          key: subRow.id,
          model: subRow._parentModel as ModelEntity,
          adapter: adapterMap.get(subRow._parentModel?.id ?? '')?.get(subRow.name),
        })),
      ]),
    [tableData, adapterMap]
  );
  const deploymentStatuses = useModelDeploymentStatuses(statusTargets);

  const resetFilters = useCallback(() => {
    dataViewState.resetFilters();
  }, [dataViewState]);

  const handleKindClick = useCallback(
    (finetuningType: FinetuningType) => {
      dataViewState.columnFiltering.set((prev: DataView.TanstackTable.ColumnFiltersState) => {
        const filtered = prev.filter((f) => f.id !== 'finetuning_type');
        return [...filtered, { id: 'finetuning_type', value: { [finetuningType]: true } }];
      });
    },
    [dataViewState.columnFiltering]
  );

  const handleDelete = async () => {
    try {
      if (!deleteTarget) {
        return false;
      }
      if (deleteTarget.kind === 'model') {
        await deleteModel({ workspace, name: deleteTarget.name });
      } else {
        await deleteAdapter({
          workspace,
          modelName: deleteTarget.modelName,
          adapter: deleteTarget.adapterName,
        });
      }
      queryClient.invalidateQueries({ queryKey: getModelsListModelsQueryKey(workspace, {}) });
      return true;
    } catch {
      return false;
    }
  };

  const makeColumns: ComponentProps<typeof DataView.Root<ModelTableRow>>['makeColumns'] =
    useCallback<NonNullable<ComponentProps<typeof DataView.Root<ModelTableRow>>['makeColumns']>>(
      ({ accessor }, { rowSelectionColumn, rowActionsColumn, rowExpansionColumn }) => [
        rowExpansionColumn({ size: ROW_SELECTION_COLUMN_SIZE }),
        rowSelectionColumn({ size: ROW_SELECTION_COLUMN_SIZE }),
        accessor('name', {
          header: 'Name',
          enableSorting: true,
          cell: ({ row }) => {
            const jobName = jobsByOutputName.get(row.original.name);
            return jobName ? (
              <Anchor asChild>
                <Link
                  to={getWorkspaceCustomizationJobDetailsRoute(workspace, jobName)}
                  className="truncate"
                  onClick={(e) => e.stopPropagation()}
                >
                  {row.original.name}
                </Link>
              </Anchor>
            ) : (
              <Text className="truncate">{row.original.name}</Text>
            );
          },
        }),
        accessor((row) => row.base_model || '-', {
          id: 'base_model',
          header: 'Base Model',
          enableSorting: false,
          meta: {
            filter: {
              type: 'custom',
              label: 'Base Model',
              renderFilter: ({ setValue, value }) => (
                <BaseModelSearchFilterField
                  dataTestId="customizations-base-model-filter"
                  workspace={workspace}
                  value={value as string | undefined}
                  onValueChange={(models: string[]) => setValue(models[0] || undefined)}
                  singleSelect
                />
              ),
            },
          },
          cell: ({ row }) => <Text className="truncate">{row.original.base_model || '-'}</Text>,
        }),
        accessor((row) => row.finetuning_type, {
          id: 'finetuning_type',
          header: 'Type',
          enableSorting: false,
          meta: {
            filter: customFilter({
              label: 'Finetuning Type',
              options: FINETUNING_TYPE_FILTER_OPTIONS,
              renderFilter: ({ setValue, value }) => (
                <FinetuningTypeFilterField
                  value={toSelectedFinetuningTypes(value)}
                  onValueChange={(v) => setValue(toFinetuningTypeFilterState(v))}
                />
              ),
            }),
          },
          cell: ({ row }) =>
            row.original.finetuning_type ? (
              <KindTag finetuningType={row.original.finetuning_type} onClick={handleKindClick} />
            ) : (
              <Text>-</Text>
            ),
        }),
        accessor('id', {
          id: 'deployment-status',
          header: 'Status',
          // Derived client-side per row (providers → served_models → deployment), so
          // there is nothing for the API to sort or filter on.
          enableSorting: false,
          size: 150,
          cell: ({ row }) => (
            <DeploymentStatusBadge
              state={deploymentStatuses.get(row.original.id)}
              isAdapter={Boolean(row.original._parentModel)}
            />
          ),
        }),
        accessor('created_at', {
          id: 'created_at',
          header: 'Created',
          enableSorting: true,
          size: 150,
          meta: {
            filter: dateTimeFilter('Created At'),
          },
          cell: ({ row }) =>
            row.original?.created_at ? <RelativeTime datetime={row.original.created_at} /> : null,
        }),
        accessor('updated_at', {
          id: 'updated_at',
          header: 'Updated',
          enableSorting: false,
          meta: {
            filter: dateTimeFilter('Updated At'),
          },
          cell: ({ row }) =>
            row.original?.updated_at ? <RelativeTime datetime={row.original.updated_at} /> : null,
        }),
        rowActionsColumn({
          size: ROW_ACTIONS_COLUMN_SIZE,
          enableResizing: false,
          cell: ({ row: { original: row } }) => {
            const isAdapter = Boolean(row._parentModel);
            const parentModel = row._parentModel;
            // Adapter rows deploy their parent: an adapter is loaded by whatever serves
            // its base model, and has no deployment of its own to create.
            const deployAction = getDeployAction(
              deploymentStatuses.get(row.id),
              parentModel ?? row
            );
            const deployEntries: QuickActionItem[] = deployAction
              ? [{ label: deployAction.label, onSelect: () => navigate(deployAction.href) }]
              : [];

            // Keyed on the row's own name either way: an adapter row links to the run that
            // produced the adapter, never to whatever produced its base model. Omitted
            // rather than disabled when nothing matched -- a model can be registered
            // outside a customization run, and then there is no job to show.
            const jobName = jobsByOutputName.get(row.name);
            const jobEntries: QuickActionItem[] = jobName
              ? [
                  {
                    label: 'Job details',
                    onSelect: () =>
                      navigate(getWorkspaceCustomizationJobDetailsRoute(workspace, jobName)),
                  },
                ]
              : [];

            const { actions, deleteAction } =
              isAdapter && parentModel
                ? {
                    actions: [
                      {
                        label: 'Model details',
                        onSelect: () => {
                          const adapter = adapterMap.get(parentModel.id)?.get(row.name);
                          onRowClick?.(parentModel, ModelDetailTab.Details, adapter);
                        },
                      },
                      ...jobEntries,
                      ...deployEntries,
                    ],
                    deleteAction: {
                      label: 'Delete Adapter' as const,
                      onSelect: () =>
                        setDeleteTarget({
                          kind: 'adapter',
                          adapterName: row.name,
                          modelName: parentModel.name,
                        }),
                    },
                  }
                : {
                    actions: [
                      {
                        label: 'Model details',
                        onSelect: () => onRowClick?.(row, ModelDetailTab.Details),
                      },
                      {
                        label: 'Chat Playground',
                        onSelect: () => onRowClick?.(row, ModelDetailTab.Chat),
                      },
                      ...jobEntries,
                      ...deployEntries,
                    ],
                    deleteAction: {
                      onSelect: () => setDeleteTarget({ kind: 'model', name: row.name }),
                    },
                  };

            return <QuickActionsMenuRoot actions={actions} deleteAction={deleteAction} />;
          },
        }),
      ],
      [
        adapterMap,
        deploymentStatuses,
        handleKindClick,
        jobsByOutputName,
        navigate,
        onRowClick,
        workspace,
      ]
    );

  const hasActiveFilters =
    Boolean(dataViewState.searchBar.state) || dataViewState.columnFiltering.state.length > 0;

  return (
    <>
      <StudioDataView
        dataViewState={dataViewState}
        searchField="name"
        makeColumns={makeColumns}
        renderBulkActions={() => (
          <DisabledReasonTooltip reason="Delete functionality is not yet available">
            <Button kind="tertiary" disabled="focusable" aria-label="Delete selected models">
              <Trash /> Delete
            </Button>
          </DisabledReasonTooltip>
        )}
        onRowClick={(row: ModelTableRow) => {
          if (row._parentModel) {
            const adapter = adapterMap.get(row._parentModel.id)?.get(row.name);
            onRowClick?.(row._parentModel, ModelDetailTab.Details, adapter);
          } else {
            onRowClick?.(row, ModelDetailTab.Details);
          }
        }}
        getRowHref={
          getModelHref &&
          ((row: ModelTableRow) =>
            row._parentModel
              ? getModelHref(
                  row._parentModel,
                  ModelDetailTab.Details,
                  adapterMap.get(row._parentModel.id)?.get(row.name)
                )
              : getModelHref(row, ModelDetailTab.Details))
        }
        attributes={{
          DataViewSearchBar: {
            placeholder: 'Search Custom Models...',
          },
          DataViewRoot: {
            data: tableData,
            totalCount: modelsResponse?.pagination?.total_results,
            requestStatus: isError ? 'error' : isLoading ? 'loading' : undefined,
            reactTableOptions: {
              getRowCanExpand: (row: { original: ModelTableRow }) =>
                Boolean(row.original.adapters?.length),
              enableSubRowSelection: false,
            },
          },
          DataViewTableContent: {
            renderErrorState: () => (
              <ErrorMessage
                header="Loading Error"
                message="There was an error loading custom models"
                slotFooter={
                  <Button type="button" kind="tertiary" onClick={() => refetch()}>
                    Retry
                  </Button>
                }
              />
            ),
            renderEmptyState: () =>
              hasActiveFilters ? (
                <EntityEmptyState
                  entity="customModels"
                  variant="no-results"
                  onClearFilters={resetFilters}
                />
              ) : placeholderComponent ? (
                <>{placeholderComponent}</>
              ) : (
                <EntityEmptyState
                  entity="customModels"
                  variant="first-use"
                  onCreate={() => navigate(getNewCustomizationJobRoute(workspace))}
                />
              ),
          },
        }}
      />
      {deleteTarget && (
        <DeleteConfirmationModal
          open
          entity={deleteTarget.kind}
          ids={[deleteTarget.kind === 'adapter' ? deleteTarget.adapterName : deleteTarget.name]}
          description={
            deleteTarget.kind === 'adapter' ? DELETE_ADAPTER_DESCRIPTION : DELETE_MODEL_DESCRIPTION
          }
          onDelete={handleDelete}
          onClose={() => setDeleteTarget(null)}
        />
      )}
    </>
  );
};
