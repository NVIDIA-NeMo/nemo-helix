// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { FilesetFileRow } from '@nemo/common/src/components/FilesetPicker/FilesetFileRow';
import type { FilesetPickerNoun } from '@nemo/common/src/components/FilesetPicker/types';
import { TextInputSpinner } from '@nemo/common/src/components/form/TextInputSpinner';
import { isAcceptedFileType } from '@nemo/common/src/utils/file';
import type { FilesetFileOutput } from '@nemo/sdk/generated/platform/schema';
import { Combobox, type ComboboxEntry } from '@nvidia/foundations-react-core';
import { type FC, useMemo } from 'react';

export interface FilesetFileComboboxProps {
  files: readonly FilesetFileOutput[];
  isLoading: boolean;
  isError: boolean;
  value: string | null;
  onChange: (path: string | null, file?: FilesetFileOutput) => void;
  acceptedFileExtensions?: readonly string[];
  noun: FilesetPickerNoun;
  disabled?: boolean;
  status?: 'error' | 'success';
  onBlur?: () => void;
  id?: string;
}

const getEmptyMessage = ({
  isError,
  isLoading,
  fileCount,
  noun,
}: {
  isError: boolean;
  isLoading: boolean;
  fileCount: number;
  noun: FilesetPickerNoun;
}): string => {
  if (isError) {
    return "Couldn't load files";
  }
  if (isLoading) {
    return 'Loading files…';
  }
  if (fileCount === 0) {
    return `This ${noun.one} has no files`;
  }
  return 'No files match';
};

export const FilesetFileCombobox: FC<FilesetFileComboboxProps> = ({
  files,
  isLoading,
  isError,
  value,
  onChange,
  acceptedFileExtensions,
  noun,
  disabled,
  status,
  onBlur,
  id,
}) => {
  const ineligibleReason = acceptedFileExtensions?.length
    ? `Needs ${acceptedFileExtensions.join(' or ')}`
    : undefined;

  const items = useMemo<ComboboxEntry[]>(
    () =>
      files.map((file) => {
        const eligible = isAcceptedFileType(file.path, acceptedFileExtensions);
        return {
          value: file.path,
          filterValue: file.path,
          disabled: !eligible,
          children: (
            <FilesetFileRow
              file={file}
              ineligibleReason={eligible ? undefined : ineligibleReason}
            />
          ),
        };
      }),
    [files, acceptedFileExtensions, ineligibleReason]
  );

  const emptyMessage = getEmptyMessage({ isError, isLoading, fileCount: files.length, noun });

  return (
    <Combobox
      id={id}
      items={items}
      value={value ?? ''}
      onValueChange={(next: string) =>
        onChange(
          next || null,
          files.find((file) => file.path === next)
        )
      }
      emptyStateMessage={emptyMessage}
      placeholder="Select a file…"
      dismissible
      disabled={disabled}
      status={status}
      attributes={{ ComboboxTrigger: { onBlur } }}
      slotEnd={isLoading ? <TextInputSpinner /> : undefined}
    />
  );
};
