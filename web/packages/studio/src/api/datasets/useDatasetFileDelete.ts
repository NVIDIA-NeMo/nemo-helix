// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  filesDeleteFile,
  getFilesListFilesetFilesQueryKey,
} from '@nemo/sdk/generated/platform/files';
import type { FilesetFileOutput } from '@nemo/sdk/generated/platform/schema';
import { getDatasetFileCacheFilters } from '@studio/api/datasets/invalidateDatasetCaches';
import { getPendingFilesetUploadPaths } from '@studio/api/datasets/useDatasetFilesUpload';
import { dropFromCachedPages, usePendingVariables } from '@studio/api/optimisticRows';
import { type QueryClient, useMutation, useQueryClient } from '@tanstack/react-query';

export interface DeleteDatasetFileParams {
  workspace: string;
  datasetName: string;
  path: string;
}

const DELETE_FILE_MUTATION_KEY = ['delete-fileset-file'] as const;
const pendingFileDeletes = {
  mutationKey: DELETE_FILE_MUTATION_KEY,
  exact: true,
  status: 'pending',
} as const;

export function getPendingDatasetFileDeletePaths(
  queryClient: QueryClient,
  workspace: string,
  datasetName: string
): Set<string> {
  const paths = new Set<string>();
  for (const mutation of queryClient.getMutationCache().findAll(pendingFileDeletes)) {
    const deletion = mutation.state.variables as DeleteDatasetFileParams;
    if (deletion.workspace === workspace && deletion.datasetName === datasetName) {
      paths.add(deletion.path);
    }
  }
  return paths;
}

export const usePendingDatasetFileDeletes = () =>
  usePendingVariables<DeleteDatasetFileParams>(DELETE_FILE_MUTATION_KEY);

export const useDatasetFileDelete = () => {
  const queryClient = useQueryClient();

  return useMutation({
    mutationKey: DELETE_FILE_MUTATION_KEY,
    mutationFn: async ({ workspace, datasetName, path }: DeleteDatasetFileParams) => {
      if (getPendingFilesetUploadPaths(queryClient, workspace, datasetName).has(path)) {
        throw new Error(`Wait for '${path}' to finish uploading before deleting it.`);
      }
      return filesDeleteFile(workspace, datasetName, path);
    },
    onSuccess: (_data, { workspace, datasetName, path }) => {
      const queryKey = getFilesListFilesetFilesQueryKey(workspace, datasetName);
      dropFromCachedPages<FilesetFileOutput>(queryClient, queryKey, (file) => file.path === path);
      for (const filters of getDatasetFileCacheFilters(workspace, datasetName, path)) {
        queryClient.removeQueries(filters);
      }
      // Closing the preview and notifying the user depend on the write, not the follow-up GET.
      void queryClient.invalidateQueries({ queryKey });
    },
  });
};
