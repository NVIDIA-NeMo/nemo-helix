// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useDatasetFileContent } from '@studio/api/datasets/useDatasetFileContent';
import {
  readRewriteMetrics,
  summarizeRewriteMetrics,
  type RewriteMetricsSummary,
} from '@studio/components/AnonymizerRecordView/rewriteMetrics';
import { parseDataFile } from '@studio/components/FileRowEditor/parse';
import { parseArtifactUrl } from '@studio/routes/AnonymizerJobDetailRoute/util';
import { useMemo } from 'react';

export interface RewriteMetricsSummaryResult {
  readonly summary: RewriteMetricsSummary | undefined;
  readonly isLoading: boolean;
  readonly error: Error | null;
}

/** Reads every record of `dataset.parquet`; the trace preview only decodes the first page. */
export const useRewriteMetricsSummary = (
  workspace: string,
  artifactUrl: string | undefined
): RewriteMetricsSummaryResult => {
  const location = parseArtifactUrl(artifactUrl);

  const { data, isLoading, error } = useDatasetFileContent({
    workspace,
    name: location?.fileset ?? '',
    path: `${location?.basePath}/dataset.parquet`,
    enabled: !!location,
  });

  const parsed = useMemo<{ summary?: RewriteMetricsSummary; parseError: Error | null }>(() => {
    if (data === undefined) {
      return { parseError: null };
    }
    try {
      const rows = parseDataFile(data, 'jsonl');
      return { summary: summarizeRewriteMetrics(rows.map(readRewriteMetrics)), parseError: null };
    } catch (err) {
      return { parseError: err instanceof Error ? err : new Error(String(err)) };
    }
  }, [data]);

  return { summary: parsed.summary, isLoading, error: error ?? parsed.parseError };
};
