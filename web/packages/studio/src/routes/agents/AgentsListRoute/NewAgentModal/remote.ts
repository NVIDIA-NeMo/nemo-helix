// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { FABRIC_CONFIG_FORMAT } from '@nemo/common/src/utils/agents';
import type { RegisterAgentRequestConfig } from '@nemo/sdk/generated/agents/schema/RegisterAgentRequestConfig';
import { z } from 'zod';

export const REMOTE_AGENT_HARNESS = 'remote-agent';

// Mirrors settings_schema.api_type in nemo-fabric's adapters/remote-agent/remote-agent.fabric-adapter.json.
export const REMOTE_AGENT_API_TYPES = [
  'openai-responses',
  'openai-completions',
  'anthropic-messages',
] as const;

export type RemoteAgentApiType = (typeof REMOTE_AGENT_API_TYPES)[number];

export const REMOTE_AGENT_API_TYPE_LABELS: Record<RemoteAgentApiType, string> = {
  'openai-responses': 'OpenAI Responses',
  'openai-completions': 'OpenAI Chat Completions',
  'anthropic-messages': 'Anthropic Messages',
};

const REMOTE_BASE_URL_PATTERN = /^https?:\/\//;

export const remoteAgentFormSchema = z.object({
  remoteBaseUrl: z.string().trim().default(''),
  remoteApiType: z.enum(REMOTE_AGENT_API_TYPES).default('openai-responses'),
  remoteModel: z.string().trim().default(''),
});

export const isRemoteBaseUrl = (url: string): boolean => REMOTE_BASE_URL_PATTERN.test(url.trim());

export const remoteBaseUrlProblem = (url: string): string | undefined => {
  if (!url.trim() || isRemoteBaseUrl(url)) {
    return undefined;
  }
  return 'Enter a URL that starts with http:// or https://.';
};

export interface RemoteAgentConfigInput {
  name: string;
  baseUrl: string;
  apiType: RemoteAgentApiType;
  model: string;
}

export const buildRemoteAgentConfig = ({
  name,
  baseUrl,
  apiType,
  model,
}: RemoteAgentConfigInput): RegisterAgentRequestConfig => ({
  config_format: FABRIC_CONFIG_FORMAT,
  name,
  default_harness: REMOTE_AGENT_HARNESS,
  harnesses: {
    [REMOTE_AGENT_HARNESS]: {
      kind: REMOTE_AGENT_HARNESS,
      settings: { base_url: baseUrl.trim(), api_type: apiType },
    },
  },
  models: { default: { provider: 'remote', model: model.trim() || name } },
  telemetry: { enabled: false },
});
