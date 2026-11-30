// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  getFilesetFilesQueryKey,
  getFilesetQueryKey,
  type ListFilesetFiles,
  type UploadFilesetFile,
} from '@nemo/common/src/api/filesets/filesetPages';
import { FilesetFileCombobox } from '@nemo/common/src/components/FilesetPicker/FilesetFileCombobox';
import { FilesetFileUpload } from '@nemo/common/src/components/FilesetPicker/FilesetFileUpload';
import {
  FilesetPickerCore,
  type FilesetPickerCoreProps,
} from '@nemo/common/src/components/FilesetPicker/FilesetPickerCore';
import {
  DEFAULT_FILESET_PICKER_NOUN,
  type FilesetFileSelection,
  type FilesetFileValue,
  type FilesetPickerNoun,
} from '@nemo/common/src/components/FilesetPicker/types';
import { getPartsFromReference } from '@nemo/common/src/namedEntity';
import { isAcceptedFileType } from '@nemo/common/src/utils/file';
import type { FilesetFileOutput } from '@nemo/sdk/generated/platform/schema';
import { FormField, Stack } from '@nvidia/foundations-react-core';
import { useQuery } from '@tanstack/react-query';
import { type FC, type ReactNode, useId, useMemo, useState } from 'react';

export interface FilesetFilePickerCoreProps extends Omit<
  FilesetPickerCoreProps,
  'value' | 'onChange' | 'errorText'
> {
  listFilesetFiles: ListFilesetFiles;
  value: FilesetFileValue;
  onChange: (value: FilesetFileValue, selection: FilesetFileSelection) => void;
  fileLabel?: ReactNode;
  /** Files with other extensions stay listed but can't be picked. Omit to accept every file. */
  acceptedFileExtensions?: readonly string[];
  /** Shown on the file field once a fileset is picked, otherwise on the fileset field. */
  errorText?: string;
  /** Offers an upload below the File field when the picked fileset is local. */
  uploadFile?: UploadFilesetFile;
}

const getFileHelp = (
  files: readonly FilesetFileOutput[],
  acceptedFileExtensions: readonly string[] | undefined,
  noun: FilesetPickerNoun
): string | undefined => {
  if (files.length === 0) {
    return `This ${noun.one} has no files`;
  }
  const extensions = acceptedFileExtensions?.join(' or ');
  if (!extensions) {
    return undefined;
  }
  if (!files.some((file) => isAcceptedFileType(file.path, acceptedFileExtensions))) {
    return `This ${noun.one} has no ${extensions} files`;
  }
  return `Select a ${extensions} file`;
};

/** Takes its fetchers so plugins can run it on `host.sdk`; Studio code uses `FilesetFilePicker`. */
export const FilesetFilePickerCore: FC<FilesetFilePickerCoreProps> = ({
  listFilesetFiles,
  value,
  onChange,
  fileLabel = 'File',
  acceptedFileExtensions,
  errorText,
  uploadFile,
  noun = DEFAULT_FILESET_PICKER_NOUN,
  ...filesetPickerProps
}) => {
  const fileFieldId = useId();
  const [uploading, setUploading] = useState(false);
  const { workspace, name } = getPartsFromReference(value.filesetRef ?? '');
  const { data, isLoading, isError, isSuccess } = useQuery({
    queryKey: getFilesetFilesQueryKey(workspace, name),
    queryFn: ({ signal }) => listFilesetFiles(workspace, name, undefined, signal),
    enabled: Boolean(value.filesetRef && name),
  });
  const { data: fileset } = useQuery({
    queryKey: getFilesetQueryKey(workspace, name),
    queryFn: ({ signal }) => filesetPickerProps.retrieveFileset(workspace, name, signal),
    enabled: Boolean(uploadFile && value.filesetRef && name),
  });
  const files = useMemo(
    () => [...(data?.data ?? [])].sort((a, b) => a.path.localeCompare(b.path)),
    [data]
  );

  const fileHelp =
    isLoading || isError ? undefined : getFileHelp(files, acceptedFileExtensions, noun);

  const disabled = filesetPickerProps.disabled || uploading;

  return (
    <Stack gap="3">
      <FilesetPickerCore
        {...filesetPickerProps}
        disabled={disabled}
        // Leaving the fileset field mustn't mark the value touched before a file is chosen.
        onBlur={value.filesetRef ? undefined : filesetPickerProps.onBlur}
        noun={noun}
        value={value.filesetRef}
        errorText={value.filesetRef ? undefined : errorText}
        onChange={(filesetRef, fileset) => onChange({ filesetRef, filePath: null }, { fileset })}
      />
      {value.filesetRef ? (
        <FormField
          id={fileFieldId}
          slotLabel={fileLabel}
          slotHelp={fileHelp}
          slotError={errorText}
          status={errorText ? 'error' : undefined}
          required={filesetPickerProps.required}
        >
          {({ status }) => (
            <FilesetFileCombobox
              id={fileFieldId}
              files={files}
              isLoading={isLoading}
              isError={isError}
              value={value.filePath}
              onChange={(filePath, file) =>
                onChange({ filesetRef: value.filesetRef, filePath }, { file })
              }
              acceptedFileExtensions={acceptedFileExtensions}
              noun={noun}
              disabled={disabled}
              onBlur={filesetPickerProps.onBlur}
              status={status === 'error' ? 'error' : undefined}
            />
          )}
        </FormField>
      ) : null}
      {/* The duplicate-name check needs the listing, or an upload could overwrite a file. */}
      {value.filesetRef && uploadFile && isSuccess && fileset?.storage.type === 'local' ? (
        <FilesetFileUpload
          key={value.filesetRef}
          workspace={workspace}
          filesetName={name}
          files={files}
          acceptedFileExtensions={acceptedFileExtensions}
          uploadFile={uploadFile}
          selectedPath={value.filePath}
          onUploaded={(file) =>
            onChange({ filesetRef: value.filesetRef, filePath: file.path }, { file })
          }
          onUploadedRemove={() => onChange({ filesetRef: value.filesetRef, filePath: null }, {})}
          onUploadingChange={setUploading}
          disabled={filesetPickerProps.disabled}
        />
      ) : null}
    </Stack>
  );
};
