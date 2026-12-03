// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  getSafeSynthesizerDownloadJobResultEvaluationReportDataQueryKey,
  safeSynthesizerDownloadJobResultEvaluationReportData,
} from '@nemo/sdk/generated/safe-synthesizer/safe-synthesizer';
import type { EvaluationReportData } from '@nemo/sdk/generated/safe-synthesizer/schema';
import { SafeSynthesizerDownloadJobResultEvaluationReportDataResponse } from '@nemo/sdk/generated/safe-synthesizer/zod/safe-synthesizer/safeSynthesizerDownloadJobResultEvaluationReportData';
import { useQuery } from '@tanstack/react-query';

export const parseEvaluationReportData = (data: unknown): EvaluationReportData | null => {
  const result = SafeSynthesizerDownloadJobResultEvaluationReportDataResponse.safeParse(data);
  if (!result.success) {
    return null;
  }
  return result.data;
};

const isNotFound = (error: unknown): boolean => {
  const status = (error as { response?: { status?: unknown } } | null)?.response?.status;
  return status === 404;
};

const fetchEvaluationReportData = async (
  workspace: string,
  job: string,
  signal: AbortSignal
): Promise<EvaluationReportData | null> => {
  try {
    const data: unknown = await safeSynthesizerDownloadJobResultEvaluationReportData(
      workspace,
      job,
      signal
    );
    return parseEvaluationReportData(data);
  } catch (error) {
    if (isNotFound(error)) {
      return null;
    }
    throw error;
  }
};

/** Resolves to null when the job has no report data or it cannot be read, so callers fall back to the summary. */
export const useEvaluationReportData = (workspace: string, job: string, enabled: boolean) =>
  useQuery({
    queryKey: getSafeSynthesizerDownloadJobResultEvaluationReportDataQueryKey(workspace, job),
    queryFn: ({ signal }) => fetchEvaluationReportData(workspace, job, signal),
    enabled,
    staleTime: Infinity,
  });
