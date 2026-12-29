// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getErrorMessage } from '@nemo/common/src/api/common/utils';
import { useToast } from '@nemo/common/src/providers/toast/useToast';
import {
  filesDeleteFile,
  getFilesDownloadFileQueryKey,
  getFilesListFilesetFilesQueryKey,
} from '@nemo/sdk/generated/platform/files';
import type { ListFilesetFilesResponse } from '@nemo/sdk/generated/platform/schema';
import { getDatasetFileContentQueryKey } from '@studio/api/datasets/invalidateDatasetCaches';
import { type QueryKey, useMutation, useQueryClient } from '@tanstack/react-query';

export interface DeleteDatasetFileParams {
  workspace: string;
  datasetName: string;
  path: string;
}

interface RemovedFile {
  queryKey: QueryKey;
  index: number;
  file: ListFilesetFilesResponse['data'][number];
}

export const useDatasetFileDelete = () => {
  const queryClient = useQueryClient();
  const toast = useToast();

  return useMutation({
    mutationFn: ({ workspace, datasetName, path }: DeleteDatasetFileParams) =>
      filesDeleteFile(workspace, datasetName, path),
    onMutate: async ({ workspace, datasetName, path }) => {
      const listings = { queryKey: getFilesListFilesetFilesQueryKey(workspace, datasetName) };
      await queryClient.cancelQueries(listings);

      const removed: RemovedFile[] = [];
      for (const [queryKey, page] of queryClient.getQueriesData<ListFilesetFilesResponse>(
        listings
      )) {
        const index = page?.data.findIndex((file) => file.path === path) ?? -1;
        if (page && index !== -1) {
          removed.push({ queryKey, index, file: page.data[index] });
          queryClient.setQueryData(queryKey, { ...page, data: page.data.toSpliced(index, 1) });
        }
      }
      return removed;
    },
    onError: (error, { path }, removed) => {
      for (const { queryKey, index, file } of removed ?? []) {
        queryClient.setQueryData<ListFilesetFilesResponse>(queryKey, (page) =>
          page && !page.data.some((entry) => entry.path === path)
            ? { ...page, data: page.data.toSpliced(index, 0, file) }
            : page
        );
      }
      toast.error(getErrorMessage(error, `Couldn't delete file '${path}'.`));
    },
    onSuccess: (_data, { workspace, datasetName, path }) => {
      queryClient.removeQueries({
        queryKey: getDatasetFileContentQueryKey(workspace, datasetName, path),
      });
      const downloadKey = getFilesDownloadFileQueryKey(workspace, datasetName, path);
      const encodedDownloadKey = getFilesDownloadFileQueryKey(
        encodeURIComponent(workspace),
        encodeURIComponent(datasetName),
        encodeURIComponent(path)
      );
      queryClient.removeQueries({ queryKey: downloadKey });
      if (encodedDownloadKey[0] !== downloadKey[0]) {
        queryClient.removeQueries({ queryKey: encodedDownloadKey });
      }
      toast.success(`Deleted file '${path}'.`);
      return queryClient.invalidateQueries({
        queryKey: getFilesListFilesetFilesQueryKey(workspace, datasetName),
      });
    },
  });
};
