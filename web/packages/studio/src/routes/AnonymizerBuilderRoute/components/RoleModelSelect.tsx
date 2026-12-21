// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { ModelWorkspaceGroup } from '@nemo/common/src/api/models/modelPages';
import { useModelSearch } from '@nemo/common/src/api/models/useModelSearch';
import { ModelSelect } from '@nemo/common/src/components/ModelSelectV2/ModelSelect';
import type { ModelSelection } from '@nemo/common/src/components/ModelSelectV2/types';
import {
  budgetBelowMaxTokens,
  reasoningChoices,
} from '@nemo/common/src/components/ReasoningSelect';
import { getPartsFromReference } from '@nemo/common/src/namedEntity';
import {
  ADAPTERS_INFIX,
  modelMaxTokensLimit,
  toInferenceModelEntityId,
} from '@nemo/common/src/utils/models';
import { CopyGeneric } from '@nemo/icons/icons';
import { useModelsGetModel } from '@nemo/sdk/generated/platform/models';
import type { ModelEntity } from '@nemo/sdk/generated/platform/schema';
import { Button, Flex, FormField, Tooltip } from '@nvidia/foundations-react-core';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import {
  anonymizerParamMetadata,
  DEFAULT_MAX_TOKENS_CEILING,
  ROLE_LABELS,
  roleMaxTokens,
} from '@studio/routes/AnonymizerBuilderRoute/constants';
import type { RoleModelsFormData } from '@studio/routes/AnonymizerBuilderRoute/schema';
import { useCallback, useEffect, useMemo, useState, type FC } from 'react';
import { useController, useFormContext, useWatch } from 'react-hook-form';

const toModelSelection = (modelId: string): ModelSelection | null => {
  if (!modelId) {
    return null;
  }
  const infixAt = modelId.indexOf(ADAPTERS_INFIX);
  if (infixAt === -1) {
    return { model: modelId };
  }
  const adapterRef = modelId.slice(infixAt + ADAPTERS_INFIX.length);
  return {
    model: modelId.slice(0, infixAt),
    adapter: adapterRef.slice(adapterRef.lastIndexOf('/') + 1),
  };
};

const withServedAdapters = (
  groups: ModelWorkspaceGroup[],
  servedModelIds: ReadonlySet<string>
): ModelWorkspaceGroup[] =>
  groups.map((group) => ({
    ...group,
    models: group.models.map((model) => ({
      ...model,
      adapters: model.adapters?.filter((adapter) =>
        servedModelIds.has(toInferenceModelEntityId(model, adapter))
      ),
    })),
  }));

interface RoleModelSelectProps {
  role: string;
  servedModelIds: ReadonlySet<string>;
  providersLoading: boolean;
  applyModel: (role: string, id: string, preferredProviders?: readonly string[]) => void;
  onCopyToAllRoles?: () => void;
}

export const RoleModelSelect: FC<RoleModelSelectProps> = ({
  role,
  servedModelIds,
  providersLoading,
  applyModel,
  onCopyToAllRoles,
}) => {
  const { control, setValue } = useFormContext<RoleModelsFormData>();
  const workspace = useWorkspaceFromPath();
  const { field, fieldState } = useController({ control, name: `roleModels.${role}.modelId` });
  const params = useWatch({ control, name: `roleModels.${role}.params` });
  const reasoning = useWatch({ control, name: `roleModels.${role}.reasoning` });
  const [open, setOpen] = useState(false);
  const value = useMemo(() => toModelSelection(field.value), [field.value]);
  const error = fieldState.error?.message;

  const baseModel = value ? getPartsFromReference(value.model) : undefined;
  const { data: modelEntity, isLoading: modelEntityLoading } = useModelsGetModel(
    baseModel?.workspace ?? '',
    baseModel?.name ?? '',
    undefined,
    { query: { enabled: Boolean(baseModel?.name), retry: false } }
  );

  const maxTokensLimit = modelEntity
    ? modelMaxTokensLimit(modelEntity.metadata, DEFAULT_MAX_TOKENS_CEILING)
    : undefined;
  const reasoningBudgetMinimum = modelEntity?.metadata?.reasoning?.budget?.minimum ?? undefined;
  const paramMetadata = useMemo(() => anonymizerParamMetadata(maxTokensLimit), [maxTokensLimit]);
  useEffect(() => {
    setValue(`roleModels.${role}.maxTokensLimit`, maxTokensLimit);
    setValue(`roleModels.${role}.reasoningBudgetMinimum`, reasoningBudgetMinimum);
  }, [maxTokensLimit, reasoningBudgetMinimum, role, setValue]);
  const maxTokens = roleMaxTokens(params?.max_tokens, maxTokensLimit);
  const modelReasoningChoices = useMemo(
    () => budgetBelowMaxTokens(reasoningChoices([modelEntity?.metadata?.reasoning]), maxTokens),
    [modelEntity?.metadata?.reasoning, maxTokens]
  );

  const isServed = useCallback(
    (model: ModelEntity) => servedModelIds.has(toInferenceModelEntityId(model)),
    [servedModelIds]
  );
  const modelSearch = useModelSearch({
    workspace,
    include: isServed,
    enabled: open && !providersLoading,
  });
  const groups = useMemo(
    () => withServedAdapters(modelSearch.groups, servedModelIds),
    [modelSearch.groups, servedModelIds]
  );

  const handleValueChange = (selection: ModelSelection) => {
    const adapter = selection.entity?.adapters?.find((entry) => entry.name === selection.adapter);
    let modelId = selection.model;
    if (selection.entity) {
      modelId = toInferenceModelEntityId(selection.entity, adapter);
    }
    field.onChange(modelId);
    setValue(`roleModels.${role}.reasoning`, undefined);
    applyModel(role, modelId, modelSearch.modelFilters.values.providers);
  };

  return (
    <FormField slotLabel="Model" required slotError={error} status={error ? 'error' : undefined}>
      <Flex align="center" gap="density-xs">
        <div className="min-w-0 flex-1">
          <ModelSelect
            value={value}
            onValueChange={handleValueChange}
            groups={groups}
            loading={modelSearch.loading || providersLoading}
            error={modelSearch.error}
            onSearchChange={modelSearch.onSearchChange}
            onLoadMore={modelSearch.onLoadMore}
            hasMore={modelSearch.hasMore}
            isLoadingMore={modelSearch.isLoadingMore}
            modelFilters={modelSearch.modelFilters}
            onOpenChange={setOpen}
            placeholder="Select a model"
            fullWidth
            dropdownSide="bottom"
            aria-label={ROLE_LABELS[role] ?? role}
            showParams
            paramsFieldMetadata={paramMetadata}
            inferenceParams={params}
            onInferenceParamsChange={(next) => setValue(`roleModels.${role}.params`, next)}
            paramsReasoning={{
              choices: modelReasoningChoices,
              loading: modelEntityLoading,
              value: reasoning,
              onChange: (next) => setValue(`roleModels.${role}.reasoning`, next),
            }}
          />
        </div>
        {onCopyToAllRoles ? (
          <Tooltip slotContent="Copy to all roles">
            <Button
              kind="tertiary"
              size="small"
              aria-label="Copy to all roles"
              disabled={!field.value}
              onClick={onCopyToAllRoles}
              className="shrink-0"
            >
              <CopyGeneric size="16" />
            </Button>
          </Tooltip>
        ) : null}
      </Flex>
    </FormField>
  );
};
