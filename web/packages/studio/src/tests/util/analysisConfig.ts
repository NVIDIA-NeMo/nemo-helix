// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { useCompassGetAnalysisConfig } from '@nemo/sdk/generated/compass/compass-analysis-configs';
import type { AnalysisConfig } from '@nemo/sdk/generated/compass/schema';

export const analysisConfig = (overrides: Partial<AnalysisConfig> = {}): AnalysisConfig => ({
  id: 'insights-analysis-config-1',
  entity_id: 'insights-analysis-config-1',
  parent: 'ws-default',
  db_version: 1,
  name: 'email-security-triage',
  workspace: 'demo-epa',
  agent: 'email-security-triage',
  enabled: true,
  default_model: 'demo-epa/slow',
  fast_model: 'demo-epa/fast',
  created_at: '2026-08-14T09:00:00Z',
  created_by: 'user@example.com',
  updated_at: '2026-08-14T09:00:00Z',
  updated_by: 'user@example.com',
  ...overrides,
});

type ConfigQueryResult = ReturnType<typeof useCompassGetAnalysisConfig>;

/** A settled config query; `undefined` settles as the 404 an agent with no config returns. */
export const analysisConfigQuery = (
  data: AnalysisConfig | undefined,
  status = data === undefined ? 404 : undefined
): ConfigQueryResult =>
  ({
    data,
    isLoading: false,
    isError: status !== undefined,
    error: status === undefined ? null : { response: { status } },
  }) as ConfigQueryResult;
