// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { filesUploadFile } from '@nemo/sdk/generated/platform/files';
import type { FilesetFileOutput } from '@nemo/sdk/generated/platform/schema';
import { invalidateDatasetCaches } from '@studio/api/datasets/invalidateDatasetCaches';
import { type UseMutationOptions, useMutation } from '@tanstack/react-query';

export interface UploadDatasetFilesParams {
  workspace: string;
  datasetName: string;
  files: File[];
}

export type UseDatasetFilesUploadOptions = Omit<
  UseMutationOptions<FilesetFileOutput[], Error, UploadDatasetFilesParams>,
  'mutationFn'
>;

/**
 * Uploads multiple files to a fileset.
 */
async function uploadFilesToDataset({
  workspace,
  datasetName,
  files,
}: UploadDatasetFilesParams): Promise<FilesetFileOutput[]> {
  const results = await Promise.allSettled(
    files.map(async (file) => {
      const blob = new Blob([await file.arrayBuffer()], {
        type: file.type || 'application/octet-stream',
      });
      return filesUploadFile(workspace, datasetName, file.name, blob);
    })
  );
  return results.map((result) => {
    if (result.status === 'rejected') {
      throw result.reason;
    }
    return result.value;
  });
}

export const useDatasetFilesUpload = (options?: UseDatasetFilesUploadOptions) => {
  return useMutation({
    ...options,
    mutationFn: uploadFilesToDataset,
    onSettled: async (data, error, variables, onMutateResult, context) => {
      // A rejected file does not undo its siblings' writes. Wait for them all, then reload.
      await invalidateDatasetCaches(variables.workspace, variables.datasetName, [
        'files',
        'content',
      ]);
      await options?.onSettled?.(data, error, variables, onMutateResult, context);
    },
  });
};
