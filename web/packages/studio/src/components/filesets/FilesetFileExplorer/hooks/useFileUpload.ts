// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getErrorMessage } from '@nemo/common/src/api/common/utils';
import type { FileContentsWithPath } from '@nemo/common/src/data-store/types';
import { useToast } from '@nemo/common/src/providers/toast/useToast';
import type { FilesetFileOutput } from '@nemo/sdk/generated/platform/schema';
import { getPendingDatasetFileDeletePaths } from '@studio/api/datasets/useDatasetFileDelete';
import { useDatasetFilesUpload } from '@studio/api/datasets/useDatasetFilesUpload';
import { renameFile } from '@studio/util/files';
import { useQueryClient } from '@tanstack/react-query';
import { useCallback, useState } from 'react';

export interface UseFileUploadOptions {
  workspace: string;
  datasetName: string;
  currentFolder?: string;
  filesList?: FilesetFileOutput[];
}

export interface UseFileUploadResult {
  /** @param targetFolder - when set, uploads into this folder instead of {@link UseFileUploadOptions.currentFolder} */
  handleUpload: (files: File[], targetFolder?: string) => Promise<void>;
  isUploading: boolean;
  pendingUploads?: (URL | File | FileContentsWithPath)[];
  pendingDuplicates: File[];
  confirmDuplicateUpload: () => Promise<void>;
  cancelDuplicateUpload: () => void;
}

export function useFileUpload(options: UseFileUploadOptions): UseFileUploadResult {
  const { workspace, datasetName, currentFolder, filesList } = options;
  const queryClient = useQueryClient();
  const toast = useToast();
  const [pendingDuplicates, setPendingDuplicates] = useState<File[]>([]);

  const {
    mutateAsync: uploadFiles,
    variables: uploadVariables,
    isPending: isUploading,
  } = useDatasetFilesUpload();

  const excludeDeletingFiles = useCallback(
    (files: File[]) => {
      const deletingPaths = getPendingDatasetFileDeletePaths(queryClient, workspace, datasetName);
      if (!deletingPaths.size) {
        return files;
      }
      const allowed = files.filter((file) => !deletingPaths.has(file.name));
      if (allowed.length < files.length) {
        toast.warning(
          'Some files are being deleted. Wait for deletion to finish before uploading them.'
        );
      }
      return allowed;
    },
    [datasetName, queryClient, toast, workspace]
  );

  const handleUpload = useCallback(
    async (files: File[], targetFolder?: string) => {
      const folder = targetFolder ?? currentFolder;
      const prefixWithFolder = (file: File): File => {
        if (folder) {
          const prefix = folder.endsWith('/') ? folder : folder + '/';
          return renameFile(file, prefix + file.name);
        }
        return file;
      };
      const modifiedFiles = excludeDeletingFiles(files.map(prefixWithFolder));
      const existingPaths = new Set(filesList?.map((f) => f.path) ?? []);

      const newFiles = modifiedFiles.filter((file) => !existingPaths.has(file.name));
      const duplicateFiles = modifiedFiles.filter((file) => existingPaths.has(file.name));

      if (newFiles.length > 0) {
        await uploadFiles({ workspace, datasetName, files: newFiles });
      }

      if (duplicateFiles.length > 0) {
        setPendingDuplicates(duplicateFiles);
      }
    },
    [uploadFiles, currentFolder, filesList, workspace, datasetName, excludeDeletingFiles]
  );

  const confirmDuplicateUpload = useCallback(async () => {
    const files = excludeDeletingFiles(pendingDuplicates);
    setPendingDuplicates([]);
    if (files.length > 0) {
      try {
        await uploadFiles({ workspace, datasetName, files });
      } catch (error) {
        const fallback = 'Failed to replace files.';
        toast.error(error instanceof Error ? getErrorMessage(error, fallback) : fallback);
      }
    }
  }, [uploadFiles, pendingDuplicates, workspace, datasetName, excludeDeletingFiles, toast]);

  const cancelDuplicateUpload = useCallback(() => {
    setPendingDuplicates([]);
  }, []);

  return {
    handleUpload,
    isUploading,
    pendingUploads: isUploading ? uploadVariables?.files : undefined,
    pendingDuplicates,
    confirmDuplicateUpload,
    cancelDuplicateUpload,
  };
}
