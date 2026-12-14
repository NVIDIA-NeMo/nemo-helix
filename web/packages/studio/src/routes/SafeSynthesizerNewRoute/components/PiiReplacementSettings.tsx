// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useModelSearch } from '@nemo/common/src/api/models/useModelSearch';
import { ControlledSwitch } from '@nemo/common/src/components/form/ControlledSwitch';
import { LabelWithInfo } from '@nemo/common/src/components/LabelWithInfo';
import { ModelSelect } from '@nemo/common/src/components/ModelSelectV2/ModelSelect';
import type { ModelSelection } from '@nemo/common/src/components/ModelSelectV2/types';
import { toInferenceModelEntityId } from '@nemo/common/src/utils/models';
import { useModelsListProviders } from '@nemo/sdk/generated/platform/model-providers';
import type { ModelEntity } from '@nemo/sdk/generated/platform/schema';
import { Flex, FormField, Stack, Text } from '@nvidia/foundations-react-core';
import { DEFAULT_LARGE_PAGE_SIZE } from '@studio/constants/constants';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import {
  PII_MODEL_REQUIRED,
  type SafeSynthesizerFormData,
} from '@studio/routes/SafeSynthesizerNewRoute/schema';
import {
  isKnownNonChatModel,
  servedModelOptions,
} from '@studio/routes/SafeSynthesizerNewRoute/servedModelOptions';
import { useCallback, useEffect, useMemo, useState } from 'react';
import { useFormContext, useFormState, useWatch } from 'react-hook-form';

const PROVIDER_FIELD = 'spec.pii_model_provider';
const MODEL_ID_FIELD = 'spec.config.replace_pii.llm.model_id';

export const NO_SERVED_MODELS =
  'No served models in this workspace. Add a model provider under Inference Providers.';

const FIELD_LAYOUT = {
  labelPosition: 'left',
  attributes: {
    FormFieldLabelGroup: { className: '!w-[225px]' },
    FormFieldHelper: { className: '!ml-[235px]' },
  },
} as const;

const PiiDiscoveryModelSelect = () => {
  const { control, setValue } = useFormContext<SafeSynthesizerFormData>();
  const { errors } = useFormState({ control, name: [PROVIDER_FIELD, MODEL_ID_FIELD] });
  const provider = useWatch({ control, name: PROVIDER_FIELD });
  const modelId = useWatch({ control, name: MODEL_ID_FIELD });
  const workspace = useWorkspaceFromPath();
  const [open, setOpen] = useState(false);

  const {
    data: providersPage,
    isLoading,
    isSuccess,
  } = useModelsListProviders(workspace, {
    page_size: DEFAULT_LARGE_PAGE_SIZE,
  });
  const options = useMemo(() => servedModelOptions(providersPage?.data ?? []), [providersPage]);
  const servedEntityIds = useMemo(
    () => new Set(options.map((option) => option.modelEntityId)),
    [options]
  );
  const include = useCallback(
    (model: ModelEntity) =>
      servedEntityIds.has(toInferenceModelEntityId(model)) && !isKnownNonChatModel(model),
    [servedEntityIds]
  );
  const modelSearch = useModelSearch({ workspace, include, enabled: open && !isLoading });

  const selected = options.find(
    (option) => option.provider === provider && option.servedModelName === modelId
  );
  const value: ModelSelection | null = selected ? { model: selected.modelEntityId } : null;
  const hasStaleSelection = isSuccess && !selected && Boolean(provider || modelId);

  useEffect(() => {
    if (!hasStaleSelection) {
      return;
    }
    setValue(PROVIDER_FIELD, '', { shouldValidate: true });
    setValue(MODEL_ID_FIELD, '', { shouldValidate: true });
  }, [hasStaleSelection, setValue]);
  const hasError = Boolean(
    errors.spec?.pii_model_provider || errors.spec?.config?.replace_pii?.llm?.model_id
  );

  let help: string | undefined;
  if (!isLoading && options.length === 0) {
    help = NO_SERVED_MODELS;
  }

  const handleValueChange = (selection: ModelSelection) => {
    const entityId = selection.entity
      ? toInferenceModelEntityId(selection.entity)
      : selection.model;
    const preferredProviders = modelSearch.modelFilters.values.providers ?? [];
    const candidates = options.filter((option) => option.modelEntityId === entityId);
    const option =
      candidates.find((candidate) => preferredProviders.includes(candidate.provider)) ??
      candidates[0];
    if (!option) {
      return;
    }
    setValue(PROVIDER_FIELD, option.provider, { shouldValidate: true });
    setValue(MODEL_ID_FIELD, option.servedModelName, { shouldValidate: true });
  };

  return (
    <FormField
      {...FIELD_LAYOUT}
      attributes={{
        ...FIELD_LAYOUT.attributes,
        FormFieldContentGroup: { className: 'min-w-0' },
      }}
      slotLabel={
        <LabelWithInfo info="Chat model used to find PII in your data, served through an Inference Gateway model provider.">
          PII detection model
        </LabelWithInfo>
      }
      slotHelp={help}
      status={hasError ? 'error' : undefined}
      slotError={hasError ? PII_MODEL_REQUIRED : undefined}
    >
      <ModelSelect
        {...modelSearch}
        loading={modelSearch.loading || isLoading}
        value={value}
        onValueChange={handleValueChange}
        onOpenChange={setOpen}
        placeholder="Select a model"
        aria-label="PII detection model"
        hideAdapters
        fullWidth
      />
    </FormField>
  );
};

export const PiiReplacementSettings = () => {
  const { control } = useFormContext<SafeSynthesizerFormData>();
  const enableReplacePii = useWatch({ control, name: 'spec.config.enable_replace_pii' });

  return (
    <Stack gap="density-2xl">
      <Text kind="label/bold/lg">PII Replacement Configuration</Text>
      <Flex direction="row" align="center" gap="density-md" className="w-full">
        <Text kind="label/regular/md" className="min-w-[200px]">
          <LabelWithInfo info="Automatically redact or replace Personally Identifiable Information (PII) prior to training the model. Highly recommended to ensure the model has no chance to learn this sensitive information.">
            enable_replace_pii
          </LabelWithInfo>
        </Text>
        <div className="flex-1">
          <ControlledSwitch
            aria-label="Enable PII replacement"
            useControllerProps={{
              name: 'spec.config.enable_replace_pii',
              control,
            }}
          />
        </div>
      </Flex>
      {enableReplacePii ? <PiiDiscoveryModelSelect /> : null}
    </Stack>
  );
};
