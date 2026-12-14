// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { zodResolver } from '@hookform/resolvers/zod';
import { getErrorMessage, isConflictError } from '@nemo/common/src/api/common/utils';
import { getBaseModelsQueryKeyPrefix } from '@nemo/common/src/api/entity-store/useBaseModels';
import {
  MODEL_CAPABILITY_OPTIONS,
  MODEL_INPUT_MODALITY_OPTIONS,
  type ModelFilterOption,
} from '@nemo/common/src/api/models/modelFilters';
import { AccessibleTitle } from '@nemo/common/src/components/AccessibleTitle';
import { FilesetPicker } from '@nemo/common/src/components/FilesetPicker';
import { ControlledCombobox } from '@nemo/common/src/components/form/ControlledCombobox';
import { ControlledTextArea } from '@nemo/common/src/components/form/ControlledTextArea';
import { ControlledTextInput } from '@nemo/common/src/components/form/ControlledTextInput';
import { LoadingButton } from '@nemo/common/src/components/LoadingButton';
import { getEntityReference } from '@nemo/common/src/namedEntity';
import { useToast } from '@nemo/common/src/providers/toast/useToast';
import { toValidEntityName } from '@nemo/common/src/utils/entityName';
import {
  getModelsListModelsQueryKey,
  useModelsCreateModel,
} from '@nemo/sdk/generated/platform/models';
import type { FilesetOutput } from '@nemo/sdk/generated/platform/schema';
import {
  Accordion,
  Button,
  Flex,
  PageHeader,
  Panel,
  Stack,
  Text,
} from '@nvidia/foundations-react-core';
import { CreateFilesetPanel } from '@studio/components/CreateFilesetPanel';
import { PANEL_COPY } from '@studio/components/CreateFilesetPanel/constants';
import { nameTakenMessage } from '@studio/components/form/entityNameCheck';
import { MODEL_DETAILS_ENABLED } from '@studio/constants/environment';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { useBreadcrumbs } from '@studio/providers/breadcrumbs/useBreadcrumbs';
import {
  buildCreateModelRequest,
  CREATE_MODEL_DEFAULT_VALUES,
  type CreateModelFormInput,
  type CreateModelFormOutput,
  createModelFormSchema,
} from '@studio/routes/NewModelRoute/schema';
import { getWorkspaceBaseModelsRoute } from '@studio/routes/utils';
import { useQueryClient } from '@tanstack/react-query';
import { type FC, useEffect, useRef, useState } from 'react';
import { useController, useForm } from 'react-hook-form';
import { useNavigate, useSearchParams } from 'react-router';

const toComboboxItems = (options: ModelFilterOption[]) =>
  options.map(({ value, label }) => ({ value, children: label }));

const CAPABILITY_ITEMS = toComboboxItems(MODEL_CAPABILITY_OPTIONS);
const MODALITY_ITEMS = toComboboxItems(MODEL_INPUT_MODALITY_OPTIONS);

const ADVANCED_SECTION = 'advanced';

export const NewModelRoute: FC = () => {
  const workspace = useWorkspaceFromPath();
  const toast = useToast();
  const navigate = useNavigate();
  const [catalogSearchParams] = useSearchParams();
  const queryClient = useQueryClient();
  const [submitError, setSubmitError] = useState<string | null>(null);
  const [filesetPanelOpen, setFilesetPanelOpen] = useState(false);
  const [openAccordionSection, setOpenAccordionSection] = useState<string>();
  const pageMountedRef = useRef(true);
  useEffect(
    () => () => {
      pageMountedRef.current = false;
    },
    []
  );

  useBreadcrumbs({
    items: [
      {
        slotLabel: 'Model Catalog',
        href: getWorkspaceBaseModelsRoute(workspace, { searchParams: catalogSearchParams }),
      },
      { slotLabel: 'Create Model' },
    ],
  });

  const {
    control,
    handleSubmit,
    setError,
    setValue,
    watch,
    formState: { errors, dirtyFields, isSubmitting },
  } = useForm<CreateModelFormInput, unknown, CreateModelFormOutput>({
    resolver: zodResolver(createModelFormSchema),
    defaultValues: CREATE_MODEL_DEFAULT_VALUES,
    mode: 'onTouched',
  });

  const { field: filesetField } = useController({ control, name: 'filesetRef' });
  const selectFileset = (filesetRef: string | null, fileset?: FilesetOutput) => {
    filesetField.onChange(filesetRef);
    if (fileset && !dirtyFields.name) {
      setValue('name', fileset.name, { shouldValidate: true });
    }
  };
  const namePreview = toValidEntityName(watch('name'), '');

  const { mutateAsync: createModel } = useModelsCreateModel();

  const goToCatalog = () =>
    navigate(getWorkspaceBaseModelsRoute(workspace, { searchParams: catalogSearchParams }));

  const onSubmit = async (values: CreateModelFormOutput) => {
    setSubmitError(null);
    const request = buildCreateModelRequest(values);
    try {
      await createModel({ workspace, data: request });
    } catch (err) {
      const message =
        err instanceof Error
          ? getErrorMessage(err, 'Failed to create model')
          : 'Failed to create model';
      if (isConflictError(err)) {
        setError('name', { message: nameTakenMessage('model', values.name, workspace) });
      } else if (request.fileset && /fileset/i.test(message)) {
        setError('filesetRef', { message });
      } else {
        setSubmitError(message);
      }
      return;
    }

    void queryClient.invalidateQueries({ queryKey: getBaseModelsQueryKeyPrefix(workspace) });
    void queryClient.invalidateQueries({ queryKey: getModelsListModelsQueryKey(workspace) });
    toast.success(`Model ${values.name} was created.`);
    if (!pageMountedRef.current) {
      return;
    }
    navigate(
      getWorkspaceBaseModelsRoute(workspace, {
        model: values.name,
        ...(!MODEL_DETAILS_ENABLED && { searchParams: catalogSearchParams }),
      }),
      { replace: true }
    );
  };

  return (
    <AccessibleTitle title="Create Model">
      <Stack className="h-full" gap="density-2xl" padding="density-2xl">
        <PageHeader
          slotHeading="Create Model"
          slotDescription="Register a model in the catalog. Point it at a model fileset and its architecture is read from the files."
        />
        <form
          className="w-full"
          aria-label="Create Model"
          onSubmit={handleSubmit(onSubmit)}
          noValidate
        >
          <Stack className="overflow-auto" gap="density-2xl" padding="density-2xl">
            <Flex align="center" justify="center" className="w-full">
              <Panel
                className="h-full w-full max-w-[600px] overflow-auto"
                elevation="high"
                density="standard"
                slotFooter={
                  <Stack gap="2">
                    {submitError ? (
                      <Text kind="body/regular/sm" className="mr-auto max-w-full text-red-400">
                        {submitError}
                      </Text>
                    ) : null}
                    <Flex justify="end" gap="density-lg" className="w-full flex-wrap">
                      <Button
                        kind="tertiary"
                        type="button"
                        disabled={isSubmitting}
                        onClick={goToCatalog}
                      >
                        Cancel
                      </Button>
                      <LoadingButton type="submit" loading={isSubmitting} disabled={isSubmitting}>
                        Create Model
                      </LoadingButton>
                    </Flex>
                  </Stack>
                }
              >
                <Stack gap="density-xl">
                  <FilesetPicker
                    purpose="model"
                    noun={PANEL_COPY.model.pickerNoun}
                    onRequestNew={() => setFilesetPanelOpen(true)}
                    workspace={workspace}
                    label="Model fileset (optional)"
                    slotHelp="Weights and config files for this model. The model's architecture is read from them after it is created."
                    value={filesetField.value}
                    onChange={selectFileset}
                    onBlur={filesetField.onBlur}
                    disabled={isSubmitting}
                    errorText={errors.filesetRef?.message}
                  />
                  <ControlledTextInput
                    label="Name"
                    disabled={isSubmitting}
                    useControllerProps={{ name: 'name', control }}
                    formFieldProps={{
                      slotHelp:
                        !errors.name && namePreview ? (
                          <>
                            Your model will be created as{' '}
                            <span className="text-primary">{namePreview}</span>
                          </>
                        ) : undefined,
                      slotError: errors.name?.message,
                      status: errors.name ? 'error' : undefined,
                    }}
                    attributes={{ Input: { autoComplete: 'off', spellCheck: false } }}
                  />
                  <ControlledTextArea
                    label="Description (optional)"
                    disabled={isSubmitting}
                    rows={2}
                    useControllerProps={{ name: 'description', control }}
                  />
                  <ControlledTextArea
                    label="System prompt (optional)"
                    disabled={isSubmitting}
                    rows={3}
                    useControllerProps={{ name: 'systemPrompt', control }}
                  />
                  <Accordion
                    className="[&>div]:border-b-0"
                    onValueChange={setOpenAccordionSection}
                    items={[
                      {
                        value: ADVANCED_SECTION,
                        chevronPosition: 'start',
                        slotTrigger: `${openAccordionSection === ADVANCED_SECTION ? 'Hide' : 'Show'} Advanced Settings`,
                        slotContent: (
                          <Stack gap="density-lg" className="pt-density-md">
                            <Text kind="body/regular/sm" className="text-secondary">
                              Leave these blank to have them filled in automatically once the model
                              is served. Automatic updates replace any values you enter here.
                            </Text>
                            <ControlledTextInput
                              label="Display name (optional)"
                              disabled={isSubmitting}
                              useControllerProps={{ name: 'displayName', control }}
                            />
                            <ControlledCombobox<'multiple'>
                              kind="multiple"
                              label="Capabilities (optional)"
                              disabled={isSubmitting}
                              items={CAPABILITY_ITEMS}
                              placeholder="Select capabilities..."
                              useControllerProps={{ name: 'capabilities', control }}
                            />
                            <Flex gap="density-lg" className="*:flex-1">
                              <ControlledCombobox<'multiple'>
                                kind="multiple"
                                label="Input modalities (optional)"
                                disabled={isSubmitting}
                                items={MODALITY_ITEMS}
                                placeholder="Select modalities..."
                                useControllerProps={{ name: 'inputModalities', control }}
                              />
                              <ControlledCombobox<'multiple'>
                                kind="multiple"
                                label="Output modalities (optional)"
                                disabled={isSubmitting}
                                items={MODALITY_ITEMS}
                                placeholder="Select modalities..."
                                useControllerProps={{ name: 'outputModalities', control }}
                              />
                            </Flex>
                            <Flex gap="density-lg" className="*:flex-1">
                              <ControlledTextInput
                                label="Context length (optional)"
                                type="number"
                                disabled={isSubmitting}
                                useControllerProps={{ name: 'contextLength', control }}
                              />
                              <ControlledTextInput
                                label="Max output tokens (optional)"
                                type="number"
                                disabled={isSubmitting}
                                useControllerProps={{ name: 'maxOutputTokens', control }}
                              />
                            </Flex>
                          </Stack>
                        ),
                      },
                    ]}
                  />
                </Stack>
              </Panel>
            </Flex>
          </Stack>
        </form>
        <CreateFilesetPanel
          open={filesetPanelOpen}
          workspace={workspace}
          purpose="model"
          onClose={() => setFilesetPanelOpen(false)}
          onCreated={(fileset) => selectFileset(getEntityReference(fileset), fileset)}
        />
      </Stack>
    </AccessibleTitle>
  );
};
