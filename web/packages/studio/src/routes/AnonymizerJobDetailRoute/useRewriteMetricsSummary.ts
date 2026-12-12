// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { readRemoteParquetObjects } from '@nemo/common/src/utils/parseRecords';
import { getFilesDownloadFileQueryKey } from '@nemo/sdk/generated/platform/files';
import { platformFetch } from '@nemo/sdk/src/utils/platformRequest';
import { getDatasetFileContentQueryKey } from '@studio/api/datasets/invalidateDatasetCaches';
import {
  readRewriteMetrics,
  REWRITE_METRIC_COLUMNS,
  summarizeRewriteMetrics,
  type RewriteMetricsSummary,
} from '@studio/components/AnonymizerRecordView/rewriteMetrics';
import { parseArtifactUrl } from '@studio/routes/AnonymizerJobDetailRoute/util';
import { useQuery } from '@tanstack/react-query';

export interface RewriteMetricsSummaryResult {
  readonly summary: RewriteMetricsSummary | undefined;
  readonly isLoading: boolean;
  readonly error: Error | null;
}

const METRIC_COLUMN_NAMES: string[] = Object.values(REWRITE_METRIC_COLUMNS);

const fetchRewriteMetricsSummary = async (
  workspace: string,
  fileset: string,
  path: string,
  signal: AbortSignal
): Promise<RewriteMetricsSummary> => {
  const [url] = getFilesDownloadFileQueryKey(
    encodeURIComponent(workspace),
    encodeURIComponent(fileset),
    encodeURIComponent(path)
  );
  const rows = await readRemoteParquetObjects(url, {
    columns: METRIC_COLUMN_NAMES,
    fetch: platformFetch,
    signal,
  });
  return summarizeRewriteMetrics(rows.map(readRewriteMetrics));
};

export const useRewriteMetricsSummary = (
  workspace: string,
  artifactUrl: string | undefined
): RewriteMetricsSummaryResult => {
  const location = parseArtifactUrl(artifactUrl);
  const fileset = location?.fileset ?? '';
  const path = `${location?.basePath}/dataset.parquet`;

  const { data, isLoading, error } = useQuery({
    queryKey: [...getDatasetFileContentQueryKey(workspace, fileset, path), 'rewrite-metrics'],
    queryFn: ({ signal }) => fetchRewriteMetricsSummary(workspace, fileset, path, signal),
    enabled: Boolean(location),
    staleTime: Infinity,
  });

  return { summary: data, isLoading, error };
};
