// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { toInferenceModelEntityId } from '@nemo/common/src/utils/models';
import type { Adapter, ModelEntity } from '@nemo/sdk/generated/platform/schema';
import type { ChatSettings } from '@studio/components/ModelChatCodePanel/chatSettings';

export type SnippetLanguage = 'cli' | 'python' | 'curl';

export const SNIPPET_LANGUAGES: {
  value: SnippetLanguage;
  label: string;
  syntax: 'bash' | 'python';
}[] = [
  { value: 'cli', label: 'CLI', syntax: 'bash' },
  { value: 'python', label: 'Python', syntax: 'python' },
  { value: 'curl', label: 'cURL', syntax: 'bash' },
];

export interface SnippetInput {
  model: ModelEntity;
  adapter: Adapter | null;
  settings: ChatSettings;
  /** The platform the snippet talks to; the CLI uses its own configured context instead. */
  baseUrl: string;
}

const PROMPT = 'Hello! What can you do?';

/** Single-quotes a value for a POSIX shell. */
const shellQuote = (value: string) => `'${value.replace(/'/g, `'\\''`)}'`;

/**
 * The params the chat sends. The gateway doesn't apply the model's saved prompt params,
 * so they go on the wire even when unchanged, or the snippet would answer differently.
 */
const getSentParams = ({ settings }: SnippetInput) => ({
  ...(settings.params.temperature !== undefined && {
    temperature: settings.params.temperature,
  }),
  ...(settings.params.max_tokens !== undefined && {
    max_tokens: settings.params.max_tokens,
  }),
});

const buildBody = (input: SnippetInput) => ({
  // Workspace-qualified, and for an adapter the composite the gateway resolves.
  model: toInferenceModelEntityId(input.model, input.adapter),
  messages: [
    ...(input.settings.systemPrompt
      ? [{ role: 'system', content: input.settings.systemPrompt }]
      : []),
    { role: 'user', content: PROMPT },
  ],
  ...getSentParams(input),
});

const buildCli = (input: SnippetInput) => {
  const { settings, model, adapter } = input;
  const sentParams = getSentParams(input);
  // The model reference carries its workspace, so `--workspace` must not be passed as well.
  return [
    `nemo chat -m ${shellQuote(toInferenceModelEntityId(model, adapter))} ${shellQuote(PROMPT)}`,
    ...(settings.systemPrompt ? [`  --system-message ${shellQuote(settings.systemPrompt)}`] : []),
    ...(sentParams.temperature !== undefined ? [`  --temperature ${sentParams.temperature}`] : []),
    ...(sentParams.max_tokens !== undefined ? [`  --max-tokens ${sentParams.max_tokens}`] : []),
  ].join(' \\\n');
};

const buildPython = (input: SnippetInput) => {
  const { model, baseUrl } = input;
  const body = JSON.stringify(buildBody(input), null, 4).replace(/\n/g, '\n    ');
  return `from nemo_helix_plugin.client.client import NemoClient
from nemo_helix_plugin.inference_gateway.client import InferenceGatewayClient
from nemo_helix_plugin.inference_gateway.types import JsonBody

client = NemoClient(base_url="${baseUrl}", workspace="${model.workspace}")
gateway = InferenceGatewayClient.from_client(client)

completion = gateway.openai_post(
    workspace="${model.workspace}",
    trailing_uri="v1/chat/completions",
    body=JsonBody(${body}),
).data()
print(completion["choices"][0]["message"]["content"])`;
};

const buildCurl = (input: SnippetInput) => {
  const { model, baseUrl } = input;
  const route = `${baseUrl}/apis/inference-gateway/v2/workspaces/${model.workspace}/openai/-/v1/chat/completions`;
  return [
    `curl -X POST ${shellQuote(route)}`,
    `  -H 'Content-Type: application/json'`,
    `  -d ${shellQuote(JSON.stringify(buildBody(input), null, 2))}`,
  ].join(' \\\n');
};

/** A one-shot chat request in `language`, carrying the chat's current settings. */
export const buildSnippet = (language: SnippetLanguage, input: SnippetInput): string => {
  switch (language) {
    case 'cli':
      return buildCli(input);
    case 'python':
      return buildPython(input);
    case 'curl':
      return buildCurl(input);
  }
};
