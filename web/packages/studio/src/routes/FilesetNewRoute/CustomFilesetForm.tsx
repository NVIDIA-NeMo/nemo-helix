// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ControlledTextArea } from '@nemo/common/src/components/form/ControlledTextArea';
import { ControlledTextInput } from '@nemo/common/src/components/form/ControlledTextInput';
import type { DatasetQualityReport } from '@nemo/common/src/utils/datasetQuality';
import { FilesetPurpose } from '@nemo/sdk/generated/platform/schema/FilesetPurpose';
import {
  Flex,
  RadioGroupInput,
  RadioGroupItem,
  RadioGroupRoot,
  Spinner,
  Stack,
  TabsContent,
  TabsTrigger,
  TabsRoot,
  Text,
  TabsList,
  Upload,
} from '@nvidia/foundations-react-core';
import { FilesetNameField } from '@studio/components/filesets/FilesetNameField';
import type { NameCheckStatus } from '@studio/components/form/entityNameCheck';
import { DatasetQualityReportView } from '@studio/routes/FilesetNewRoute/components/DatasetQualityReportView';
import { PURPOSE_OPTIONS } from '@studio/routes/FilesetNewRoute/constants';
import { toFileList } from '@studio/routes/FilesetNewRoute/helpers';
import type { DatasetFormFields } from '@studio/routes/FilesetNewRoute/types';
import { SecretSearchableSelect } from '@studio/routes/SecretsListRoute/SecretSearchableSelect';
import type { FC, FormEventHandler, RefObject } from 'react';
import { type Control, Controller, type FieldErrors, type UseFormSetValue } from 'react-hook-form';

interface CustomFilesetFormProps {
  control: Control<DatasetFormFields>;
  errors: FieldErrors<DatasetFormFields>;
  setValue: UseFormSetValue<DatasetFormFields>;
  isSubmitPending: boolean;
  purpose: FilesetPurpose;
  workspace: string;
  /** A fileset this form already created, which the name check must not count as taken. */
  ownName?: string;
  onNameStatusChange: (status: NameCheckStatus) => void;
  storageTab: 'local' | 'external';
  setStorageTab: (value: 'local' | 'external') => void;
  selectedSecretName: string | undefined;
  secretKeyLabel: string;
  isValidating: boolean;
  qualityReports: DatasetQualityReport[];
  qualityReportRef: RefObject<HTMLDivElement | null>;
  onFormSubmit: FormEventHandler<HTMLFormElement>;
  onFilesChange: (files: File[]) => void;
  onClearQualityReports: () => void;
  onRequestNewSecret: () => void;
}

export const CustomFilesetForm: FC<CustomFilesetFormProps> = ({
  control,
  errors,
  setValue,
  isSubmitPending,
  purpose,
  workspace,
  ownName,
  onNameStatusChange,
  storageTab,
  setStorageTab,
  selectedSecretName,
  secretKeyLabel,
  isValidating,
  qualityReports,
  qualityReportRef,
  onFormSubmit,
  onFilesChange,
  onClearQualityReports,
  onRequestNewSecret,
}) => {
  return (
    <form onSubmit={onFormSubmit}>
      <Stack gap="density-2xl">
        <Flex direction="col" gap="density-lg">
          <FilesetNameField
            control={control}
            name="name"
            label="Fileset Name"
            workspace={workspace}
            ownName={ownName}
            onStatusChange={onNameStatusChange}
            disabled={isSubmitPending}
          />

          <ControlledTextArea
            label="Description (optional)"
            disabled={isSubmitPending}
            useControllerProps={{ name: 'description', control }}
          />
        </Flex>

        <Flex direction="col" gap="density-lg" className="w-full min-w-0">
          <Text kind="label/bold/lg">Purpose</Text>
          <Text kind="body/regular/md">
            Purpose determines which metadata fields are available and can&apos;t be changed after
            the fileset is created.
          </Text>
          <Controller
            control={control}
            name="purpose"
            render={({ field }) => (
              <RadioGroupRoot
                kind="tile"
                name={field.name}
                value={field.value}
                onValueChange={(value) => field.onChange(value as FilesetPurpose)}
              >
                {PURPOSE_OPTIONS.map((option) => (
                  <RadioGroupItem key={option.value}>
                    <Stack gap="density-xs">
                      <Flex align="center" gap="2">
                        <RadioGroupInput value={option.value} />
                        <Text kind="body/bold/lg">{option.label}</Text>
                      </Flex>
                      <Text kind="body/regular/md" color="secondary" className="pl-6">
                        {option.description}
                      </Text>
                    </Stack>
                  </RadioGroupItem>
                ))}
              </RadioGroupRoot>
            )}
          />
        </Flex>

        <Flex direction="col" gap="density-lg" className="w-full min-w-0">
          <Text kind="label/bold/lg">Source</Text>
          <Text kind="body/regular/md">
            Upload files for local read/write access, or provide a URL and a workspace secret for
            external read-only access.
          </Text>

          <TabsRoot
            className="w-full min-w-0"
            value={storageTab}
            onValueChange={(value) => {
              const next = value as 'local' | 'external';
              setStorageTab(next);
              if (next === 'local') {
                setValue('url', '', { shouldValidate: false });
                setValue('secretKey', '', { shouldValidate: false });
              } else {
                onClearQualityReports();
              }
            }}
          >
            <TabsList>
              <TabsTrigger value="local">Upload</TabsTrigger>
              <TabsTrigger value="external">External</TabsTrigger>
            </TabsList>
            <TabsContent className="w-full min-w-0 p-0 items-stretch" value="local">
              <Stack gap="density-md" className="w-full">
                <Upload
                  accept="text/csv,text/json,.jsonl,.parquet"
                  multiple
                  onValueChange={(files) => {
                    const list = Array.isArray(files) ? files : files ? [files] : undefined;
                    void onFilesChange(toFileList(list));
                  }}
                >
                  Supports JSONL, JSON, CSV, and Parquet files up to 50 MB.
                </Upload>
                {purpose === FilesetPurpose.dataset && (
                  <Stack gap="density-sm" ref={qualityReportRef}>
                    {isValidating && <Spinner size="small" description="Validating dataset…" />}
                    {qualityReports.map((report) => (
                      <DatasetQualityReportView key={report.fileName} report={report} />
                    ))}
                  </Stack>
                )}
              </Stack>
            </TabsContent>
            <TabsContent className="w-full min-w-0 p-0 items-stretch" value="external">
              <Stack gap="density-lg" className="w-full min-w-0">
                <ControlledTextInput
                  label="URL"
                  disabled={isSubmitPending}
                  useControllerProps={{ name: 'url', control }}
                />
                <SecretSearchableSelect
                  workspace={workspace}
                  queryEnabled={storageTab === 'external' && Boolean(workspace)}
                  ensureOptionValue={selectedSecretName || undefined}
                  useControllerProps={{ control, name: 'secretKey' }}
                  onRequestNewSecret={onRequestNewSecret}
                  triggerPlaceholder=""
                  formFieldProps={{
                    slotLabel: secretKeyLabel,
                    slotInfo:
                      'Select a secret that stores the credential for this URL, or choose New Secret to create one.',
                    slotError: errors.secretKey?.message,
                  }}
                />
              </Stack>
            </TabsContent>
          </TabsRoot>
        </Flex>
      </Stack>
    </form>
  );
};
