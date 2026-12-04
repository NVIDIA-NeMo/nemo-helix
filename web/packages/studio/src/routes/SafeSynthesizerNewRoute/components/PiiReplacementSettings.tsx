// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useModelSearch } from '@nemo/common/src/api/models/useModelSearch';
import { ControlledSelect } from '@nemo/common/src/components/form/ControlledSelect';
import { ControlledSwitch } from '@nemo/common/src/components/form/ControlledSwitch';
import { ControlledTextInput } from '@nemo/common/src/components/form/ControlledTextInput';
import { ModelSelect } from '@nemo/common/src/components/ModelSelectV2/ModelSelect';
import type { ModelSelection } from '@nemo/common/src/components/ModelSelectV2/types';
import { getEntityReference } from '@nemo/common/src/namedEntity';
import { toInferenceModelEntityId } from '@nemo/common/src/utils/models';
import { InfoCircle } from '@nemo/icons/icons';
import { useModelsListProviders } from '@nemo/sdk/generated/platform/model-providers';
import type { ModelEntity, ModelProvider } from '@nemo/sdk/generated/platform/schema';
import { Button, Flex, FormField, Stack, Text, Tooltip } from '@nvidia/foundations-react-core';
import { DEFAULT_LARGE_PAGE_SIZE } from '@studio/constants/constants';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import {
  PII_MODEL_REQUIRED,
  type SafeSynthesizerFormData,
} from '@studio/routes/SafeSynthesizerNewRoute/schema';
import {
  isKnownNonChatModel,
  type ServedModelOption,
  servedModelOptions,
} from '@studio/routes/SafeSynthesizerNewRoute/servedModelOptions';
import { useCallback, useMemo, useState } from 'react';
import { useFormContext, useFormState, useWatch } from 'react-hook-form';

const PROVIDER_FIELD = 'spec.pii_model_provider';
const MODEL_ID_FIELD = 'spec.config.replace_pii.llm.model_id';

const FIELD_LAYOUT = {
  labelPosition: 'left',
  attributes: {
    FormFieldLabelGroup: { className: '!w-[225px]' },
    FormFieldHelper: { className: '!ml-[235px]' },
  },
} as const;

const labelWithInfo = (label: string, info: string) => (
  <>
    {label}
    <Tooltip slotContent={info} side="bottom">
      <InfoCircle className="inline ml-density-sm" />
    </Tooltip>
  </>
);

interface ServedModelSelectProps {
  options: ServedModelOption[];
  isLoading: boolean;
  onEnterManually: () => void;
}

const ServedModelSelect = ({ options, isLoading, onEnterManually }: ServedModelSelectProps) => {
  const { control, setValue } = useFormContext<SafeSynthesizerFormData>();
  const { errors } = useFormState({ control, name: [PROVIDER_FIELD, MODEL_ID_FIELD] });
  const provider = useWatch({ control, name: PROVIDER_FIELD });
  const modelId = useWatch({ control, name: MODEL_ID_FIELD });
  const workspace = useWorkspaceFromPath();
  const [open, setOpen] = useState(false);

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
  const hasError = Boolean(
    errors.spec?.pii_model_provider || errors.spec?.config?.replace_pii?.llm?.model_id
  );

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
    <Stack gap="density-xs">
      <FormField
        {...FIELD_LAYOUT}
        attributes={{
          ...FIELD_LAYOUT.attributes,
          FormFieldContentGroup: { className: 'min-w-0' },
        }}
        slotLabel={labelWithInfo(
          'PII detection model',
          'Chat model used to find PII in your data, served through an Inference Gateway model provider.'
        )}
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
      <Stack gap="density-xs" className="pl-[235px]">
        {selected ? <Text kind="body/regular/sm">Served by {selected.provider}</Text> : null}
        <Flex>
          <Button kind="tertiary" size="small" onClick={onEnterManually}>
            Model not listed? Enter a provider and model ID
          </Button>
        </Flex>
      </Stack>
    </Stack>
  );
};

interface ManualModelFieldsProps {
  providers: readonly ModelProvider[];
  isLoading: boolean;
  onPickServedModel?: () => void;
}

const ManualModelFields = ({ providers, isLoading, onPickServedModel }: ManualModelFieldsProps) => {
  const { control } = useFormContext<SafeSynthesizerFormData>();
  const providerItems = useMemo(
    () =>
      providers.map((provider) => {
        const reference = getEntityReference(provider);
        return { value: reference, children: reference };
      }),
    [providers]
  );

  let providerHelp: string | undefined;
  if (!isLoading && providerItems.length === 0) {
    providerHelp = 'No model providers in this workspace. Add one under Inference Providers.';
  }

  return (
    <>
      <ControlledSelect
        useControllerProps={{ name: PROVIDER_FIELD, control }}
        items={providerItems}
        loading={isLoading}
        placeholder="Select a model provider"
        formFieldProps={{
          ...FIELD_LAYOUT,
          slotLabel: labelWithInfo(
            'Model provider',
            'Inference Gateway model provider that serves the LLM used to find PII in your data.'
          ),
          slotHelp: providerHelp,
        }}
      />
      <ControlledTextInput
        useControllerProps={{ name: MODEL_ID_FIELD, control }}
        label={labelWithInfo(
          'Model ID',
          'Model the selected provider serves, used to find PII in your data.'
        )}
        formFieldProps={{
          ...FIELD_LAYOUT,
          slotHelp: onPickServedModel ? (
            <Button kind="tertiary" size="small" onClick={onPickServedModel}>
              Pick from served models
            </Button>
          ) : undefined,
        }}
      />
    </>
  );
};

const PiiDiscoveryModelFields = () => {
  const { control } = useFormContext<SafeSynthesizerFormData>();
  const workspace = useWorkspaceFromPath();
  const { data: providersPage, isLoading } = useModelsListProviders(workspace, {
    page_size: DEFAULT_LARGE_PAGE_SIZE,
  });
  const providers = useMemo(() => providersPage?.data ?? [], [providersPage?.data]);
  const options = useMemo(() => servedModelOptions(providers), [providers]);
  const provider = useWatch({ control, name: PROVIDER_FIELD });
  const modelId = useWatch({ control, name: MODEL_ID_FIELD });
  const [manualEntry, setManualEntry] = useState<boolean>();

  const hasOptions = options.length > 0;
  const holdsUnlistedModel =
    Boolean(provider || modelId) &&
    !options.some((option) => option.provider === provider && option.servedModelName === modelId);
  const showManualFields = manualEntry ?? (!isLoading && (!hasOptions || holdsUnlistedModel));

  if (showManualFields) {
    return (
      <ManualModelFields
        providers={providers}
        isLoading={isLoading}
        onPickServedModel={hasOptions ? () => setManualEntry(false) : undefined}
      />
    );
  }
  return (
    <ServedModelSelect
      options={options}
      isLoading={isLoading}
      onEnterManually={() => setManualEntry(true)}
    />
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
          enable_replace_pii
          <Tooltip
            slotContent="Automatically redact or replace Personally Identifiable Information (PII) prior to training the model. Highly recommended to ensure the model has no chance to learn this sensitive information."
            side="bottom"
          >
            <InfoCircle className="inline ml-density-sm" />
          </Tooltip>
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
      {enableReplacePii ? <PiiDiscoveryModelFields /> : null}
    </Stack>
  );
};
