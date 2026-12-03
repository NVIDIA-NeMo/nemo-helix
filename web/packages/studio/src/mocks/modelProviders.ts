// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { DEFAULT_WORKSPACE } from '@nemo/common/src/models/constants';
import type { ModelProvider } from '@nemo/sdk/generated/platform/schema';

export const httpProvider = (overrides: Partial<ModelProvider> = {}): ModelProvider => ({
  name: 'http-provider',
  workspace: DEFAULT_WORKSPACE,
  host_url: 'https://api.example.com/v1',
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-01T00:00:00Z',
  ...overrides,
});

export const bedrockProvider = (overrides: Partial<ModelProvider> = {}): ModelProvider => ({
  name: 'bedrock',
  workspace: DEFAULT_WORKSPACE,
  backend_type: 'aws_bedrock_runtime',
  backend_config: {},
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-01T00:00:00Z',
  ...overrides,
});
