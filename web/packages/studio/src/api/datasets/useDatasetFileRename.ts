// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  filesDeleteFile,
  filesDownloadFile,
  filesUploadFile,
  getFilesDownloadFileQueryKey,
  getFilesListFilesetFilesQueryKey,
} from '@nemo/sdk/generated/platform/files';
import type { FilesetFileOutput } from '@nemo/sdk/generated/platform/schema';
import type { EntityIdentifier } from '@studio/api/common/types';
import { getDatasetFileContentQueryKey } from '@studio/api/datasets/invalidateDatasetCaches';
import { getPendingDatasetFileDeletePaths } from '@studio/api/datasets/useDatasetFileDelete';
import { getPendingFilesetUploadPaths } from '@studio/api/datasets/useDatasetFilesUpload';
import {
  type QueryClient,
  type UseMutationOptions,
  useMutation,
  useMutationState,
  useQueryClient,
} from '@tanstack/react-query';

type RenameDatasetFileParams = Required<EntityIdentifier> & {
  path: string;
  newFilePath: string;
};

export const FILESET_RELOCATION_KEY = ['fileset-relocation'] as const;

type PendingRelocation = Required<EntityIdentifier> & ({ path: string } | { filePaths: string[] });

export const usePendingFilesetRelocations = () =>
  useMutationState({
    filters: { mutationKey: FILESET_RELOCATION_KEY, status: 'pending' },
    select: (mutation) => mutation.state.variables as PendingRelocation,
  });

export function reconcileFileRelocation(
  queryClient: QueryClient,
  workspace: string,
  name: string,
  paths: Iterable<string>
): Promise<void[]> {
  const updates = [
    queryClient.invalidateQueries({ queryKey: getFilesListFilesetFilesQueryKey(workspace, name) }),
  ];
  for (const path of paths) {
    updates.push(
      queryClient.invalidateQueries({
        queryKey: getDatasetFileContentQueryKey(workspace, name, path),
      }),
      queryClient.invalidateQueries({
        queryKey: getFilesDownloadFileQueryKey(workspace, name, path),
        exact: true,
      }),
      queryClient.invalidateQueries({
        queryKey: [
          ...getFilesDownloadFileQueryKey(
            encodeURIComponent(workspace),
            encodeURIComponent(name),
            encodeURIComponent(path)
          ),
          'range',
        ],
      })
    );
  }
  return Promise.all(updates);
}

export type UseDatasetFileRenameOptions = Omit<
  UseMutationOptions<FilesetFileOutput, Error, RenameDatasetFileParams>,
  'mutationFn'
>;

/**
 * Core rename logic: download file, upload to new path, delete original.
 * Exported for reuse in other mutations (e.g., move files).
 */
export async function renameDatasetFile(
  queryClient: QueryClient,
  { workspace, name, path, newFilePath }: RenameDatasetFileParams
): Promise<FilesetFileOutput> {
  if (path === newFilePath) {
    throw new Error('Choose a different destination for this file.');
  }
  const checkPaths = () => {
    const uploads = getPendingFilesetUploadPaths(queryClient, workspace, name);
    const deletes = getPendingDatasetFileDeletePaths(queryClient, workspace, name);
    for (const candidate of [path, newFilePath]) {
      if (uploads.has(candidate) || deletes.has(candidate)) {
        throw new Error(`Wait for the upload or deletion of '${candidate}' to finish.`);
      }
    }
  };

  checkPaths();
  const blob = await filesDownloadFile(workspace, name, path);
  if (!blob) {
    throw new Error('Invalid response while downloading file.');
  }

  // Upload to new path
  checkPaths();
  const uploadResult = await filesUploadFile(workspace, name, newFilePath, blob);

  // Delete the original
  await filesDeleteFile(workspace, name, path);

  return uploadResult;
}

export const useDatasetFileRename = (options?: UseDatasetFileRenameOptions) => {
  const queryClient = useQueryClient();
  return useMutation({
    ...options,
    mutationKey: [...FILESET_RELOCATION_KEY, 'rename'],
    mutationFn: (params: RenameDatasetFileParams) => renameDatasetFile(queryClient, params),
    onSettled: async (data, error, variables, onMutateResult, context) => {
      const { workspace, name, path, newFilePath } = variables;
      await reconcileFileRelocation(queryClient, workspace, name, new Set([path, newFilePath]));
      await options?.onSettled?.(data, error, variables, onMutateResult, context);
    },
  });
};
