/*
 * SPDX-FileCopyrightText: Copyright (c) 2022-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
 * SPDX-License-Identifier: Apache-2.0
 *
 * NVIDIA CORPORATION, its affiliates and licensors retain all intellectual
 * property and proprietary rights in and to this material, related
 * documentation and any modifications thereto. Any use, reproduction,
 * disclosure or distribution of this material and related documentation
 * without an express license agreement from NVIDIA CORPORATION or
 * its affiliates is strictly prohibited.
 */

import {
  getBaseModelsQueryKeyPrefix,
  useBaseModels,
} from '@nemo/common/src/api/entity-store/useBaseModels';
import { AccessibleTitle } from '@nemo/common/src/components/AccessibleTitle';
import { useStudioDataViewState } from '@nemo/common/src/hooks/useStudioDataViewState';
import { getSortParam } from '@nemo/common/src/utils/query';
import { useModelsGetModel } from '@nemo/sdk/generated/platform/models';
import type { ModelEntity, ModelEntitySortField } from '@nemo/sdk/generated/platform/schema';
import { Flex, PageHeader, Stack } from '@nvidia/foundations-react-core';
import { CreateModelButton } from '@studio/components/CreateModelButton';
import { CustomizeModelButton } from '@studio/components/dataViews/CustomModelsDataView/CustomizeModelButton';
import { ModelCatalogDataView } from '@studio/components/dataViews/ModelCatalogDataView';
import {
  ALL_MODELS_TAB,
  FINE_TUNABLE_TAB,
} from '@studio/components/dataViews/ModelCatalogDataView/catalogTabs';
import {
  isSupportedFilter,
  toModelEntityFilter,
} from '@studio/components/dataViews/ModelCatalogDataView/filterColumns';
import { ModelPanel } from '@studio/components/sidePanels/ModelPanels/ModelPanel';
import {
  isModelPanelTab,
  MODEL_PANEL_DEFAULT_TAB,
} from '@studio/components/sidePanels/ModelPanels/ModelPanel/constants';
import { CUSTOMIZER_ENABLED, MODEL_DETAILS_ENABLED } from '@studio/constants/environment';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { useBreadcrumbs } from '@studio/providers/breadcrumbs/useBreadcrumbs';
import { getBaseModelDetailRoute, getWorkspaceBaseModelsRoute } from '@studio/routes/utils';
import { useQueryClient } from '@tanstack/react-query';
import { useEffect, useMemo, type FC } from 'react';
import { Navigate, useNavigate, useParams, useSearchParams } from 'react-router';

export const WorkspaceBaseModelsRoute: FC = () => {
  const workspace = useWorkspaceFromPath();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [searchParams] = useSearchParams();
  const { modelName: modelNameParam, modelTab } = useParams<{
    modelName?: string;
    modelTab?: string;
  }>();

  useBreadcrumbs({
    items: [{ slotLabel: 'Model Catalog' }],
  });

  // Column filter ids aren't all API fields (e.g. `lora`, `size`); toModelEntityFilter maps them.
  const dataViewState = useStudioDataViewState<Record<string, unknown>>({
    defaultSort: [{ id: 'name', desc: false }],
    defaultTab: ALL_MODELS_TAB,
  });

  const { set: setColumnFilters, state: columnFilters } = dataViewState.columnFiltering;
  useEffect(() => {
    if (columnFilters.every(isSupportedFilter)) {
      return;
    }
    setColumnFilters(columnFilters.filter(isSupportedFilter));
  }, [columnFilters, setColumnFilters]);

  // `useParams()` already returns decoded values; route helpers handle encoding.
  const modelNameFromPath = modelNameParam ?? '';

  const nameSearch = dataViewState.apiFilter.searchText;
  const allColumnFilters = dataViewState.apiFilter.filter;
  const isFineTunableTab = CUSTOMIZER_ENABLED && dataViewState.tab.state === FINE_TUNABLE_TAB;
  const filter = useMemo(
    () => toModelEntityFilter(allColumnFilters, nameSearch, isFineTunableTab),
    [allColumnFilters, nameSearch, isFineTunableTab]
  );
  const hasActiveFilters = !!filter;

  const sort = getSortParam(dataViewState.sorting.state) as ModelEntitySortField;

  const baseModels = useBaseModels({
    workspace,
    filter,
    sort,
  });
  const { models } = baseModels;

  const modelInList = useMemo(
    () => !!modelNameFromPath && models.some((m) => m.name === modelNameFromPath),
    [modelNameFromPath, models]
  );
  const { data: modelFromApi, isLoading: isModelFromApiLoading } = useModelsGetModel(
    workspace,
    modelNameFromPath ?? '',
    undefined,
    {
      query: {
        enabled: !!workspace && !!modelNameFromPath && !modelInList,
      },
    }
  );

  const selectedModel = useMemo(() => {
    if (!modelNameFromPath) {
      return null;
    }
    const fromList = models.find((m) => m.name === modelNameFromPath);
    if (fromList) {
      return fromList;
    }
    if (modelFromApi?.name === modelNameFromPath) {
      return modelFromApi;
    }
    return null;
  }, [modelNameFromPath, models, modelFromApi]);

  const handleOpenModel = (model: ModelEntity) => {
    if (MODEL_DETAILS_ENABLED) {
      navigate(getBaseModelDetailRoute(workspace, model.name));
      return;
    }
    navigate(getWorkspaceBaseModelsRoute(workspace, { model: model.name, searchParams }));
  };

  const handleClosePanel = () => {
    navigate(getWorkspaceBaseModelsRoute(workspace, { searchParams }));
  };

  /** Base models can only be deleted when no `model_providers` entries reference them. */
  const allowModelDelete = !!selectedModel && !(selectedModel.model_providers?.length ?? 0);

  if ((modelNameFromPath || modelTab !== undefined) && !isModelPanelTab(modelTab)) {
    return (
      <Navigate
        replace
        to={getWorkspaceBaseModelsRoute(workspace, {
          model: modelNameFromPath,
          tab: MODEL_PANEL_DEFAULT_TAB,
          searchParams,
        })}
      />
    );
  }

  return (
    <AccessibleTitle title="Model Catalog">
      <ModelPanel
        allowModelDelete={allowModelDelete}
        onModelDeleted={() => {
          if (!selectedModel) {
            return;
          }
          void queryClient.invalidateQueries({
            queryKey: getBaseModelsQueryKeyPrefix(selectedModel.workspace),
          });
          void queryClient.invalidateQueries({
            queryKey: getBaseModelsQueryKeyPrefix(workspace),
          });
        }}
        open={!!modelNameFromPath && (!!selectedModel || isModelFromApiLoading)}
        loading={!!modelNameFromPath && !selectedModel && isModelFromApiLoading}
        overviewProps={{
          slotActions: (
            <Flex gap="density-md" align="center">
              {CUSTOMIZER_ENABLED && selectedModel && (
                <CustomizeModelButton model={selectedModel} workspace={workspace} />
              )}
            </Flex>
          ),
        }}
        model={selectedModel ?? undefined}
        showCustomizationDetails={CUSTOMIZER_ENABLED}
        defaultTab={modelTab}
        onTabChange={(tab) =>
          navigate(
            getWorkspaceBaseModelsRoute(workspace, {
              model: modelNameFromPath,
              tab,
              searchParams,
            })
          )
        }
        onOpenChange={(open) => !open && handleClosePanel()}
      />
      <Stack className="h-full min-h-0" gap="density-2xl" padding="density-2xl">
        <PageHeader
          className="p-0 shrink-0"
          slotHeading="Model Catalog"
          slotActions={<CreateModelButton />}
        />
        <ModelCatalogDataView
          workspace={workspace}
          dataViewState={dataViewState}
          baseModels={baseModels}
          hasActiveFilters={hasActiveFilters}
          onModelClick={handleOpenModel}
        />
      </Stack>
    </AccessibleTitle>
  );
};
