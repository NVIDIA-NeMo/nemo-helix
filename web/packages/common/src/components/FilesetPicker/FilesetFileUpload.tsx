// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getErrorMessage } from '@nemo/common/src/api/common/utils';
import {
  getFilesetFileContentQueryKey,
  getFilesetFilesQueryKey,
  type UploadFilesetFile,
} from '@nemo/common/src/api/filesets/filesetPages';
import { isAcceptedFileType } from '@nemo/common/src/utils/file';
import type { FilesetFileOutput } from '@nemo/sdk/generated/platform/schema';
import { Text, Upload } from '@nvidia/foundations-react-core';
import { useQueryClient } from '@tanstack/react-query';
import { type ComponentProps, type FC, useEffect, useState } from 'react';

type UploadItem = NonNullable<
  Extract<ComponentProps<typeof Upload>, { multiple?: false }>['value']
>;

interface UploadState {
  item: UploadItem;
  controller?: AbortController;
  path?: string;
}

export interface FilesetFileUploadProps {
  workspace: string;
  filesetName: string;
  files: readonly FilesetFileOutput[];
  acceptedFileExtensions?: readonly string[];
  uploadFile: UploadFilesetFile;
  selectedPath: string | null;
  onUploaded: (file: FilesetFileOutput) => void;
  onUploadedRemove: () => void;
  onUploadingChange: (uploading: boolean) => void;
  disabled?: boolean;
}

const getRefusal = (
  fileName: string,
  files: readonly FilesetFileOutput[],
  acceptedFileExtensions: readonly string[] | undefined
): string | undefined => {
  if (!isAcceptedFileType(fileName, acceptedFileExtensions)) {
    return `Choose a ${acceptedFileExtensions?.join(' or ')} file.`;
  }
  if (files.some((file) => file.path === fileName)) {
    return 'A file with this name already exists. Rename your file or select the existing file.';
  }
  return undefined;
};

export const FilesetFileUpload: FC<FilesetFileUploadProps> = ({
  workspace,
  filesetName,
  files,
  acceptedFileExtensions,
  uploadFile,
  selectedPath,
  onUploaded,
  onUploadedRemove,
  onUploadingChange,
  disabled,
}) => {
  const queryClient = useQueryClient();
  const [upload, setUpload] = useState<UploadState | null>(null);

  // Unmounting has no event handler, so abort a running upload here; it then never selects a file.
  const uploadController = upload?.controller;
  useEffect(() => {
    return () => {
      uploadController?.abort();
    };
  }, [uploadController]);

  const uploadCard = selectedPath === (upload?.path ?? null) ? upload : null;
  if (selectedPath && !uploadCard) {
    return null;
  }

  const start = async (item: UploadItem) => {
    const refusal = getRefusal(item.file.name, files, acceptedFileExtensions);
    if (refusal) {
      setUpload({ item: { ...item, status: 'error', errorMessage: refusal } });
      return;
    }

    const controller = new AbortController();
    setUpload({ item: { ...item, status: 'uploading' }, controller });
    onUploadingChange(true);
    try {
      const uploaded = await uploadFile(
        workspace,
        filesetName,
        item.file.name,
        item.file.slice(0, item.file.size, 'application/octet-stream'),
        controller.signal
      );
      await Promise.all([
        queryClient.invalidateQueries({
          queryKey: getFilesetFilesQueryKey(workspace, filesetName),
        }),
        queryClient.invalidateQueries({
          queryKey: getFilesetFileContentQueryKey(workspace, filesetName, uploaded.path),
        }),
      ]);
      if (controller.signal.aborted) {
        setUpload(null);
        return;
      }
      setUpload({ item: { ...item, status: 'success' }, path: uploaded.path });
      onUploaded(uploaded);
    } catch (error) {
      await queryClient.invalidateQueries({
        queryKey: getFilesetFilesQueryKey(workspace, filesetName),
      });
      if (controller.signal.aborted) {
        setUpload(null);
        return;
      }
      const fallback = "Couldn't upload the file. Try again.";
      setUpload({
        item: {
          ...item,
          status: 'error',
          errorMessage: error instanceof Error ? getErrorMessage(error, fallback) : fallback,
        },
      });
    } finally {
      onUploadingChange(false);
    }
  };

  return (
    <>
      {selectedPath === null && (
        <Text kind="label/semibold/sm" className="text-center text-secondary">
          OR
        </Text>
      )}
      <Upload
        // KUI has no controlled "empty" value, so remount when a file comes or goes.
        key={uploadCard?.item.id ?? 'empty'}
        accept={acceptedFileExtensions?.join(',')}
        multiple={false}
        listKind="card"
        showPreview={false}
        disabled={disabled}
        value={uploadCard?.item}
        // Removing the card calls this without an item, despite the type.
        onValueChange={(item: UploadItem | undefined) => {
          if (item) {
            void start(item);
          }
        }}
        onFileRemove={() => {
          if (uploadCard?.controller) {
            uploadCard.controller.abort();
            return;
          }
          setUpload(null);
          if (uploadCard?.path) {
            onUploadedRemove();
          }
        }}
        slotAnchor="Upload a file"
        attributes={{ UploadInputElement: { 'aria-label': 'Upload a file' } }}
        renderInput={(trigger) => (uploadCard ? null : trigger)}
      />
    </>
  );
};
