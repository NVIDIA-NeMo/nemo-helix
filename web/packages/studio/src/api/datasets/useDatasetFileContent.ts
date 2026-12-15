// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { fetchFileContent, type FetchFileContentParams } from '@nemo/common/src/utils/fileContent';
import type { EntityIdentifier } from '@studio/api/common/types';
import { getDatasetFileContentQueryKey } from '@studio/api/datasets/invalidateDatasetCaches';
import {
  queryOptions,
  useQuery,
  type UseQueryOptions,
  useSuspenseQuery,
} from '@tanstack/react-query';

type UseDatasetFileContentParams = Required<EntityIdentifier> &
  Pick<FetchFileContentParams, 'path' | 'range' | 'fullContent' | 'fileSize'>;

export type UseDatasetFilesOptions = Omit<UseQueryOptions<string, Error>, 'queryFn' | 'queryKey'> &
  UseDatasetFileContentParams;

export const datasetFileContentQueryOptions = ({
  workspace,
  name,
  path,
  range,
  fullContent,
  fileSize,
}: UseDatasetFileContentParams) =>
  queryOptions<string, Error>({
    staleTime: Infinity, // We should prevent refetching full files (costly) unless directly invalidated
    queryKey: [
      ...getDatasetFileContentQueryKey(workspace!, name, path),
      ...(range ? range.map((bound) => String(bound)) : []),
      ...(fullContent ? ['full'] : []),
    ],
    queryFn: () =>
      fetchFileContent({ workspace: workspace!, name, path, range, fullContent, fileSize }),
  });

export const useDatasetFileContent = ({
  workspace,
  name,
  path,
  range,
  fullContent,
  fileSize,
  ...options
}: UseDatasetFilesOptions) => {
  return useQuery({
    ...datasetFileContentQueryOptions({ workspace, name, path, range, fullContent, fileSize }),
    enabled: Boolean(workspace && name && path),
    ...options,
  });
};

export const useDatasetFileContentSuspense = ({
  workspace,
  name,
  path,
  range,
  fullContent,
  fileSize,
  ...options
}: UseDatasetFilesOptions) => {
  return useSuspenseQuery({
    ...datasetFileContentQueryOptions({ workspace, name, path, range, fullContent, fileSize }),
    ...options,
  });
};
