// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { partitionDatasetFiles } from '@nemo/common/src/utils/customizerDatasetFiles';
import { useFilesListFilesetFiles } from '@nemo/sdk/generated/platform/files';
import type { FilesetFileOutput } from '@nemo/sdk/generated/platform/schema';
import { parseFilesetUri } from '@studio/hooks/useCustomizationFiles/utils';

export interface DatasetFileDiscoveryResult {
  training: FilesetFileOutput[];
  validation: FilesetFileOutput[];
  hasRequiredFiles: boolean;
  isPending: boolean;
  /**
   * Set when listing the fileset's files failed (network/API/permissions).
   * Distinct from "the fileset is empty" — callers should render a retryable
   * load error rather than a dataset-quality error.
   */
  error: Error | null;
}

/**
 * Lists every file in a fileset (no path filter) and partitions them into
 * training / validation buckets with partitionDatasetFiles.
 */
export const useDatasetFileDiscovery = ({
  fileset,
}: {
  fileset?: string;
}): DatasetFileDiscoveryResult => {
  const { workspace, name } = parseFilesetUri(fileset ?? '');
  const enabled = !!workspace && !!name;

  const {
    data: filesResponse,
    isPending,
    error,
  } = useFilesListFilesetFiles(workspace, name, undefined, {
    query: {
      enabled,
      select: (res) => res.data,
    },
  });

  const { training, validation } = partitionDatasetFiles(filesResponse ?? []);

  return {
    training,
    validation,
    hasRequiredFiles: training.length > 0,
    isPending: enabled && isPending,
    error: error ?? null,
  };
};
