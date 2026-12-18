// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { FileTag, type FileTagStatus } from '@nemo/common/src/components/FileTag';
import {
  getAcceptedFileExtensions,
  hadInvalidFileTypeError,
  hadTooManyFilesError,
} from '@nemo/common/src/components/FileUpload/util';
import { formatFileSize } from '@nemo/common/src/components/UploadModal/utils';
import { DocumentNew } from '@nemo/icons/icons';
import { Block, Flex, FormField, Text } from '@nvidia/foundations-react-core';
import classNames from 'classnames';
import {
  type FC,
  type MouseEvent,
  type MouseEventHandler,
  type ReactNode,
  useCallback,
  useState,
} from 'react';
import {
  type DropEvent,
  type DropzoneOptions,
  type FileRejection,
  useDropzone,
} from 'react-dropzone';

const defaultRenderFileTag: RenderFileTagFn = (file, disabled, onRemove) => {
  return (
    <FileTag
      fileName={file.name}
      description={formatFileSize(file.size)}
      disabled={disabled}
      onRemove={onRemove}
    />
  );
};

/**
 * Renders one selected file. FileUpload wraps each result in a list item, so return the file's
 * `FileTag` (or other content) without a list wrapper.
 */
export type RenderFileTagFn = (
  file: File,
  disabled: boolean,
  onRemove: MouseEventHandler<HTMLButtonElement>
) => ReactNode;

export interface FileUploadProps extends DropzoneOptions {
  label?: string;
  required?: boolean;
  helperText?: ReactNode;
  errorText?: ReactNode;
  disabled?: boolean;
  files?: File[];
  onRemoveFile: (file: File) => void;
  renderFileTag?: RenderFileTagFn;
  status?: FileTagStatus;
  filesClassName?: string;
}

/**
 * A generic file upload that allows drag and drop
 */
export const FileUpload: FC<FileUploadProps> = ({
  label,
  helperText,
  errorText,
  disabled = false,
  files,
  onRemoveFile,
  renderFileTag = defaultRenderFileTag,
  accept,
  multiple = true,
  onDropAccepted,
  onDropRejected,
  status,
  filesClassName,
  ...dropOptions
}) => {
  const [fileErrorText, setFileErrorText] = useState<string>();

  const handleDropAccepted = useCallback(
    (acceptedFiles: File[], event: DropEvent) => {
      setFileErrorText(undefined);
      onDropAccepted?.(acceptedFiles, event);
    },
    [onDropAccepted]
  );

  const handleDropRejected = useCallback(
    (fileRejections: FileRejection[], event: DropEvent) => {
      if (hadTooManyFilesError(fileRejections)) {
        setFileErrorText('Only one file may be uploaded');
      } else if (hadInvalidFileTypeError(fileRejections)) {
        setFileErrorText(
          accept
            ? `File type must be one of: ${getAcceptedFileExtensions(accept).join(', ')}`
            : 'Invalid file type'
        );
        return;
      } else {
        setFileErrorText('An unknown error occurred');
      }
      onDropRejected?.(fileRejections, event);
    },
    [accept, onDropRejected]
  );

  const { getRootProps, getInputProps, isDragActive } = useDropzone({
    accept,
    multiple,
    disabled,
    onDropAccepted: handleDropAccepted,
    onDropRejected: handleDropRejected,
    ...dropOptions,
    useFsAccessApi: false, // Fixes issue with react-dropzone and playwright.
  });

  const getDropBoxText = () => {
    if (isDragActive) {
      return 'Drop here...';
    }
    if (multiple) {
      return 'Drop files or click to select files';
    }
    return 'Drop a file or click to select a file';
  };

  const dropboxProps = {
    ...getRootProps(),
  };

  const createFileRemoveHandler = (file: File) => (event: MouseEvent<HTMLButtonElement>) => {
    event.stopPropagation();
    setFileErrorText(undefined);
    onRemoveFile(file);
  };

  const getBorderColor = () => {
    if (status === 'error') {
      return 'border-feedback-danger';
    }
    if (status === 'success') {
      return 'border-feedback-success';
    }
    // 'pending' and 'idle' both use default border
    return 'border-input-border-default';
  };

  const shownError = fileErrorText || errorText;

  return (
    <FormField
      slotLabel={label}
      labelable={false}
      status={shownError ? 'error' : undefined}
      slotError={shownError}
      slotHelp={helperText}
    >
      <Block
        {...dropboxProps}
        className={`
          flex items-center gap-2 border-2 border-dashed ${getBorderColor()} bg-display-bg-canvas
          ${files ? 'p-1.5' : 'p-3'}
          ${disabled ? 'cursor-not-allowed' : 'cursor-pointer'}
        `}
      >
        <input {...getInputProps()} aria-label={label} data-testid="dropzone" />
        {files ? (
          <ul
            role="list"
            aria-label="Selected files"
            className={classNames('flex w-full flex-col gap-density-xs', filesClassName)}
          >
            {files.map((file) => (
              <li key={`${file.name}-${file.size}-${file.lastModified}`}>
                {renderFileTag(file, disabled, createFileRemoveHandler(file))}
              </li>
            ))}
          </ul>
        ) : (
          <Flex gap="density-xs" align="center" justify="center" className="w-full">
            <DocumentNew />
            <Text className="text-secondary">{getDropBoxText()}</Text>
          </Flex>
        )}
      </Block>
    </FormField>
  );
};
