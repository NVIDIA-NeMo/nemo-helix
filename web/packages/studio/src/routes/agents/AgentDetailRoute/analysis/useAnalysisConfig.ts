// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useCompassGetAnalysisConfig } from '@nemo/sdk/generated/compass/compass-analysis-configs';
import type { AnalysisConfig } from '@nemo/sdk/generated/compass/schema';
import { useLatestAnalysisRunStatus } from '@studio/api/useLatestAnalysisRun';

export interface AnalysisConfigState {
  config?: AnalysisConfig;
  isLoading: boolean;
  /** The agent has never had analysis set up, so its first run saves the picked models. */
  notFound: boolean;
  loadFailed: boolean;
  /** A new run can start: the config settled (or is absent) and no earlier run is in flight. */
  canRun: boolean;
}

export const useAnalysisConfig = (workspace: string, agent?: string): AnalysisConfigState => {
  const { blocksNewRun } = useLatestAnalysisRunStatus(workspace, agent);
  const {
    data: config,
    isLoading,
    isError,
    error,
  } = useCompassGetAnalysisConfig(workspace, agent ?? '', {
    query: { enabled: !!agent, retry: false },
  });

  const notFound =
    isError && (error as { response?: { status?: number } })?.response?.status === 404;
  const loadFailed = isError && !notFound;

  return {
    config,
    isLoading,
    notFound,
    loadFailed,
    canRun: !!agent && !isLoading && !loadFailed && !blocksNewRun,
  };
};
