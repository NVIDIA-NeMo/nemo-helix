// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { filesUploadFile } from '@nemo/sdk/generated/platform/files';
import type { FilesetFileOutput } from '@nemo/sdk/generated/platform/schema';
import { invalidateDatasetCaches } from '@studio/api/datasets/invalidateDatasetCaches';
import {
  type QueryClient,
  type UseMutationOptions,
  useMutation,
  useMutationState,
} from '@tanstack/react-query';

export interface UploadDatasetFilesParams {
  workspace: string;
  datasetName: string;
  files: File[];
}

const FILESET_UPLOAD_KEY = ['upload-fileset-files'] as const;
const pendingUploads = { mutationKey: FILESET_UPLOAD_KEY, exact: true, status: 'pending' } as const;

export function getPendingFilesetUploadPaths(
  queryClient: QueryClient,
  workspace: string,
  datasetName: string
): Set<string> {
  const paths = new Set<string>();
  for (const mutation of queryClient.getMutationCache().findAll(pendingUploads)) {
    const upload = mutation.state.variables as UploadDatasetFilesParams;
    if (upload.workspace === workspace && upload.datasetName === datasetName) {
      for (const file of upload.files) {
        paths.add(file.name);
      }
    }
  }
  return paths;
}

export const usePendingFilesetUploads = () =>
  useMutationState({
    filters: pendingUploads,
    select: (mutation) => mutation.state.variables as UploadDatasetFilesParams,
  });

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
    mutationKey: FILESET_UPLOAD_KEY,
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
