// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { FilesetFileOutput } from '@nemo/sdk/generated/platform/schema';
import type { EntityIdentifier } from '@studio/api/common/types';
import {
  FILESET_RELOCATION_KEY,
  reconcileFileRelocation,
  renameDatasetFile,
} from '@studio/api/datasets/useDatasetFileRename';
import {
  type UseMutationOptions,
  type UseMutationResult,
  useMutation,
  useQueryClient,
} from '@tanstack/react-query';

type MoveDatasetFilesParams = Required<EntityIdentifier> & {
  /** Array of file paths to move */
  filePaths: string[];
  /** Target folder path (empty string for root) */
  targetFolder: string;
};

export type UseDatasetFilesMoveOptions = Omit<
  UseMutationOptions<FilesetFileOutput[], Error, MoveDatasetFilesParams>,
  'mutationFn'
>;

/**
 * Gets the new file path after moving to a target folder.
 * Preserves the original filename but changes the directory.
 */
const getNewFilePath = (originalPath: string, targetFolder: string): string => {
  const fileName = originalPath.split('/').pop() || originalPath;

  if (!targetFolder) {
    // Moving to root
    return fileName;
  }

  // Ensure target folder doesn't have trailing slash
  const normalizedFolder = targetFolder.endsWith('/') ? targetFolder.slice(0, -1) : targetFolder;
  return `${normalizedFolder}/${fileName}`;
};

export const useDatasetFilesMove = (
  options?: UseDatasetFilesMoveOptions
): UseMutationResult<FilesetFileOutput[], Error, MoveDatasetFilesParams> => {
  const queryClient = useQueryClient();
  const moveDatasetFiles = async ({
    workspace,
    name,
    filePaths,
    targetFolder,
  }: MoveDatasetFilesParams): Promise<FilesetFileOutput[]> => {
    const destinations = new Set<string>();
    const moves: { path: string; newFilePath: string }[] = [];
    for (const path of filePaths) {
      const newFilePath = getNewFilePath(path, targetFolder);
      if (destinations.has(newFilePath)) {
        throw new Error(`Multiple selected files would move to '${newFilePath}'.`);
      }
      destinations.add(newFilePath);
      if (path !== newFilePath) {
        moves.push({ path, newFilePath });
      }
    }

    const results: FilesetFileOutput[] = [];
    for (const { path, newFilePath } of moves) {
      // Reuse the rename logic (download → upload → delete)
      const result = await renameDatasetFile(queryClient, { workspace, name, path, newFilePath });
      results.push(result);
    }

    return results;
  };

  return useMutation({
    ...options,
    mutationKey: [...FILESET_RELOCATION_KEY, 'move'],
    mutationFn: moveDatasetFiles,
    onSettled: async (data, error, variables, onMutateResult, context) => {
      const { workspace, name, filePaths, targetFolder } = variables;
      const paths = new Set(filePaths);
      for (const path of filePaths) {
        paths.add(getNewFilePath(path, targetFolder));
      }
      await reconcileFileRelocation(queryClient, workspace, name, paths);
      await options?.onSettled?.(data, error, variables, onMutateResult, context);
    },
  });
};
