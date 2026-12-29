// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  filesDeleteFile,
  getFilesDownloadFileQueryKey,
  getFilesListFilesetFilesQueryKey,
} from '@nemo/sdk/generated/platform/files';
import type { ListFilesetFilesResponse } from '@nemo/sdk/generated/platform/schema';
import { getDatasetFileContentQueryKey } from '@studio/api/datasets/invalidateDatasetCaches';
import { useMutation, useMutationState, useQueryClient } from '@tanstack/react-query';

export interface DeleteDatasetFileParams {
  workspace: string;
  datasetName: string;
  path: string;
}

const DELETE_FILE_MUTATION_KEY = ['delete-fileset-file'] as const;

export const usePendingDatasetFileDeletes = () =>
  useMutationState({
    filters: { mutationKey: DELETE_FILE_MUTATION_KEY, exact: true, status: 'pending' },
    select: (mutation) => mutation.state.variables as DeleteDatasetFileParams,
  });

export const useDatasetFileDelete = () => {
  const queryClient = useQueryClient();

  return useMutation({
    mutationKey: DELETE_FILE_MUTATION_KEY,
    mutationFn: ({ workspace, datasetName, path }: DeleteDatasetFileParams) =>
      filesDeleteFile(workspace, datasetName, path),
    onSuccess: (_data, { workspace, datasetName, path }) => {
      const listings = { queryKey: getFilesListFilesetFilesQueryKey(workspace, datasetName) };
      queryClient.setQueriesData<ListFilesetFilesResponse>(listings, (page) => {
        const index = page?.data.findIndex((file) => file.path === path) ?? -1;
        return page && index !== -1 ? { ...page, data: page.data.toSpliced(index, 1) } : page;
      });
      queryClient.removeQueries({
        queryKey: getDatasetFileContentQueryKey(workspace, datasetName, path),
      });
      const downloadKey = getFilesDownloadFileQueryKey(workspace, datasetName, path);
      const encodedDownloadKey = getFilesDownloadFileQueryKey(
        encodeURIComponent(workspace),
        encodeURIComponent(datasetName),
        encodeURIComponent(path)
      );
      queryClient.removeQueries({ queryKey: downloadKey, exact: true });
      queryClient.removeQueries({ queryKey: [...encodedDownloadKey, 'range'] });
      // Closing the preview and notifying the user depend on the write, not the follow-up GET.
      void queryClient.invalidateQueries(listings);
    },
  });
};
