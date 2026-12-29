// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getErrorMessage } from '@nemo/common/src/api/common/utils';
import {
  useBaseModelsCount,
  type UseBaseModelsResult,
} from '@nemo/common/src/api/entity-store/useBaseModels';
import * as DataView from '@nemo/common/src/components/DataView/internal';
import {
  StudioDataView,
  type StudioDataViewTab,
} from '@nemo/common/src/components/DataView/StudioDataView';
import { EntityEmptyState } from '@nemo/common/src/components/EntityEmptyState';
import { ErrorPanel } from '@nemo/common/src/components/ErrorPanel';
import type { StudioDataViewState } from '@nemo/common/src/hooks/useStudioDataViewState';
import { FINE_TUNABLE_MODEL_FILTER, getModelEntityChatStatus } from '@nemo/common/src/utils/models';
import { getModelType, MODEL_TYPE_TRAITS } from '@nemo/common/src/utils/modelType';
import type { ModelEntity } from '@nemo/sdk/generated/platform/schema';
import { Flex, Select, Spinner } from '@nvidia/foundations-react-core';
import { BaseModelCard } from '@studio/components/BaseModelCard';
import {
  ALL_MODELS_TAB,
  FINE_TUNABLE_TAB,
} from '@studio/components/dataViews/ModelCatalogDataView/catalogTabs';
import { makeFilterColumns } from '@studio/components/dataViews/ModelCatalogDataView/filterColumns';
import { VirtualizedCardGrid } from '@studio/components/VirtualizedCardGrid';
import { CUSTOMIZER_ENABLED } from '@studio/constants/environment';
import { useMemo, useRef, type FC } from 'react';

const SORT_OPTIONS = [
  { value: 'name', children: 'Alphabetical (A-Z)' },
  { value: '-name', children: 'Alphabetical (Z-A)' },
  { value: 'created_at', children: 'Created (Newest First)' },
  { value: '-created_at', children: 'Created (Oldest First)' },
];

const getRequestStatus = (isLoading: boolean, isError: boolean) => {
  if (isLoading) {
    return 'loading';
  }
  if (isError) {
    return 'error';
  }
  return 'success';
};

export interface ModelCatalogDataViewProps {
  workspace: string;
  dataViewState: StudioDataViewState;
  baseModels: UseBaseModelsResult;
  hasActiveFilters: boolean;
  onModelClick: (model: ModelEntity) => void;
}

export const ModelCatalogDataView: FC<ModelCatalogDataViewProps> = ({
  workspace,
  dataViewState,
  baseModels,
  hasActiveFilters,
  onModelClick,
}) => {
  const { models, isLoading, isError, error, hasNextPage, fetchNextPage, isFetchNextPageError } =
    baseModels;

  const scrollContainerRef = useRef<HTMLDivElement>(null);
  const makeColumns = useMemo(() => makeFilterColumns(workspace), [workspace]);

  const allModelsTotal = useBaseModelsCount({ workspace, enabled: CUSTOMIZER_ENABLED });
  const fineTunableTotal = useBaseModelsCount({
    workspace,
    filter: FINE_TUNABLE_MODEL_FILTER,
    enabled: CUSTOMIZER_ENABLED,
  });
  const tabs = useMemo<StudioDataViewTab[]>(
    () => [
      { value: ALL_MODELS_TAB, label: 'All', total: allModelsTotal },
      { value: FINE_TUNABLE_TAB, label: 'Fine-tunable', total: fineTunableTotal },
    ],
    [allModelsTotal, fineTunableTotal]
  );

  const clearFilters = () => {
    dataViewState.resetFilters();
    dataViewState.tab.set(ALL_MODELS_TAB);
  };

  const sortSelectValue = dataViewState.sorting.state[0]
    ? dataViewState.sorting.state[0].desc
      ? `-${dataViewState.sorting.state[0].id}`
      : dataViewState.sorting.state[0].id
    : 'name';

  return (
    <StudioDataView<ModelEntity>
      dataViewState={dataViewState}
      makeColumns={makeColumns}
      searchField="name"
      scrollContainerRef={scrollContainerRef}
      tabs={CUSTOMIZER_ENABLED ? tabs : undefined}
      toolbarSlotEnd={
        <Flex gap="density-md" align="center">
          <Select
            className="w-fit"
            items={SORT_OPTIONS}
            value={sortSelectValue}
            onValueChange={(value) => {
              const desc = value.startsWith('-');
              dataViewState.sorting.set([{ id: desc ? value.slice(1) : value, desc }]);
            }}
          />
        </Flex>
      }
      attributes={{
        DataViewRoot: {
          data: models,
          totalCount: models.length,
          requestStatus: getRequestStatus(isLoading, isError || isFetchNextPageError),
        },
        DataViewSearchBar: { placeholder: 'Search Models...' },
      }}
    >
      <DataView.CustomContent<ModelEntity>
        renderLoadingState={() => (
          <Flex align="center" justify="center" className="h-full">
            <Spinner size="large" description="Loading base models..." />
          </Flex>
        )}
        renderEmptyState={() =>
          hasActiveFilters ? (
            <EntityEmptyState
              entity="baseModels"
              variant="no-results"
              onClearFilters={clearFilters}
            />
          ) : (
            <EntityEmptyState entity="baseModels" variant="first-use" />
          )
        }
        renderErrorState={() => (
          <ErrorPanel
            errorMessage={getErrorMessage(error ?? new Error('Failed to load base models.'))}
          />
        )}
      >
        {({ rows }) => (
          <VirtualizedCardGrid
            items={rows.map((r) => r.original)}
            renderCard={(model) => (
              <BaseModelCard
                model={model}
                isChatAvailable={
                  MODEL_TYPE_TRAITS[getModelType(model)].generatesText &&
                  getModelEntityChatStatus(model) === 'enabled'
                }
                showCustomizationBadges={CUSTOMIZER_ENABLED}
                onClick={() => onModelClick(model)}
              />
            )}
            getItemKey={(model) => `${model.workspace}/${model.name}`}
            scrollContainerRef={scrollContainerRef}
            hasMore={hasNextPage}
            onLoadMore={fetchNextPage}
          />
        )}
      </DataView.CustomContent>
    </StudioDataView>
  );
};
