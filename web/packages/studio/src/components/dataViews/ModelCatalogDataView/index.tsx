// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getErrorMessage } from '@nemo/common/src/api/common/utils';
import type { UseBaseModelsResult } from '@nemo/common/src/api/entity-store/useBaseModels';
import * as DataView from '@nemo/common/src/components/DataView/internal';
import { StudioDataView } from '@nemo/common/src/components/DataView/StudioDataView';
import { EntityEmptyState } from '@nemo/common/src/components/EntityEmptyState';
import { ErrorPanel } from '@nemo/common/src/components/ErrorPanel';
import type { StudioDataViewState } from '@nemo/common/src/hooks/useStudioDataViewState';
import { getModelEntityChatStatus } from '@nemo/common/src/utils/models';
import type { ModelEntity } from '@nemo/sdk/generated/platform/schema';
import { Checkbox, Flex, Select, Spinner, Text, Tooltip } from '@nvidia/foundations-react-core';
import { BaseModelCard } from '@studio/components/BaseModelCard';
import {
  CUSTOMIZABLE_FILTER_ID,
  FINE_TUNABLE_KEY,
  makeFilterColumns,
} from '@studio/components/dataViews/ModelCatalogDataView/filterColumns';
import { VirtualizedCardGrid } from '@studio/components/VirtualizedCardGrid';
import { CUSTOMIZER_ENABLED } from '@studio/constants/environment';
import { tooltipClassName } from '@studio/styles/common';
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

  const customizableChecked = CUSTOMIZER_ENABLED
    ? !!(
        dataViewState.columnFiltering.state.find((f) => f.id === CUSTOMIZABLE_FILTER_ID)?.value as
          | Partial<Record<typeof FINE_TUNABLE_KEY, true>>
          | undefined
      )?.[FINE_TUNABLE_KEY]
    : false;

  const handleCustomizableToggle = (checked: boolean) => {
    dataViewState.columnFiltering.set((prev) => {
      const others = prev.filter((f) => f.id !== CUSTOMIZABLE_FILTER_ID);
      if (!checked) {
        return others;
      }
      return [...others, { id: CUSTOMIZABLE_FILTER_ID, value: { [FINE_TUNABLE_KEY]: true } }];
    });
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
      toolbarSlotEnd={
        <Flex gap="density-md" align="center">
          {CUSTOMIZER_ENABLED && (
            <Tooltip
              slotContent={
                <div className={tooltipClassName}>
                  <Text>
                    Show only models that can be fine-tuned. Inference-only models (e.g. from custom
                    providers) are hidden.
                  </Text>
                </div>
              }
              side="bottom"
            >
              <Flex
                align="center"
                className="h-10 shrink-0 px-density-md rounded-md border border-base bg-surface-raised"
              >
                <Checkbox
                  attributes={{
                    CheckboxInput: { id: 'base-models-filter-customizable' },
                    Label: {
                      htmlFor: 'base-models-filter-customizable',
                      // "Fine-tunable" otherwise wraps at the hyphen when the toolbar is tight.
                      className: 'whitespace-nowrap',
                    },
                  }}
                  checked={customizableChecked}
                  slotLabel="Fine-tunable"
                  onCheckedChange={(checked) => handleCustomizableToggle(!!checked)}
                />
              </Flex>
            </Tooltip>
          )}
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
              onClearFilters={dataViewState.resetFilters}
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
                isChatAvailable={getModelEntityChatStatus(model) === 'enabled'}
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
