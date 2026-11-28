// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  getFilesetFilesQueryKey,
  type ListFilesetFiles,
} from '@nemo/common/src/api/filesets/filesetPages';
import { FilesetFileCombobox } from '@nemo/common/src/components/FilesetPicker/FilesetFileCombobox';
import {
  FilesetPickerCore,
  type FilesetPickerCoreProps,
} from '@nemo/common/src/components/FilesetPicker/FilesetPickerCore';
import {
  DEFAULT_FILESET_PICKER_NOUN,
  type FilesetFileSelection,
  type FilesetFileValue,
} from '@nemo/common/src/components/FilesetPicker/types';
import { getPartsFromReference } from '@nemo/common/src/namedEntity';
import { isAcceptedFileType } from '@nemo/common/src/utils/file';
import { FormField, Stack } from '@nvidia/foundations-react-core';
import { useQuery } from '@tanstack/react-query';
import { type FC, type ReactNode, useId, useMemo } from 'react';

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
}

/** Takes its fetchers so plugins can run it on `host.sdk`; Studio code uses `FilesetFilePicker`. */
export const FilesetFilePickerCore: FC<FilesetFilePickerCoreProps> = ({
  listFilesetFiles,
  value,
  onChange,
  fileLabel = 'File',
  acceptedFileExtensions,
  errorText,
  noun = DEFAULT_FILESET_PICKER_NOUN,
  ...filesetPickerProps
}) => {
  const fileFieldId = useId();
  const { workspace, name } = getPartsFromReference(value.filesetRef ?? '');
  const { data, isLoading, isError } = useQuery({
    queryKey: getFilesetFilesQueryKey(workspace, name),
    queryFn: ({ signal }) => listFilesetFiles(workspace, name, undefined, signal),
    enabled: Boolean(value.filesetRef && name),
  });
  const files = useMemo(
    () => [...(data?.data ?? [])].sort((a, b) => a.path.localeCompare(b.path)),
    [data]
  );

  const fileMissing = Boolean(
    value.filePath && data && !files.some((file) => file.path === value.filePath)
  );
  // A saved path fills the list, which hides the listbox's own empty-state message.
  const fileError =
    errorText ??
    (fileMissing
      ? `This file is no longer in this ${noun.one}. Select another one.`
      : isError
        ? `Couldn't load the files in this ${noun.one}. Try again later.`
        : undefined);

  const extensions = acceptedFileExtensions?.join(' or ');
  const eligibleCount = files.filter((file) =>
    isAcceptedFileType(file.path, acceptedFileExtensions)
  ).length;
  const fileHelp =
    isLoading || isError
      ? undefined
      : files.length === 0
        ? `This ${noun.one} has no files`
        : eligibleCount === 0
          ? `This ${noun.one} has no ${extensions} files`
          : extensions
            ? `Select a ${extensions} file`
            : undefined;

  return (
    <Stack gap="3">
      <FilesetPickerCore
        {...filesetPickerProps}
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
          slotError={fileError}
          status={fileError ? 'error' : undefined}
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
              disabled={filesetPickerProps.disabled}
              onBlur={filesetPickerProps.onBlur}
              status={status === 'error' ? 'error' : undefined}
            />
          )}
        </FormField>
      ) : null}
    </Stack>
  );
};
