// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { toInferenceModelName } from '@nemo/common/src/utils/models';
import type { Adapter, ModelEntity } from '@nemo/sdk/generated/platform/schema';
import type { ChatSettings } from '@studio/routes/ModelDetailRoute/chat/chatSettings';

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

/**
 * The model name code has to send: `workspace/name`, and for an adapter the composite the
 * gateway resolves (`base&adapters/workspace/adapter`), the same value the chat sends.
 */
export const toGatewayModelRef = (model: ModelEntity, adapter: Adapter | null) =>
  `${model.workspace}/${toInferenceModelName(model, adapter)}`;

export interface SnippetInput {
  model: ModelEntity;
  adapter: Adapter | null;
  settings: ChatSettings;
  defaults: ChatSettings;
  /** The platform the snippet talks to; the CLI uses its own configured context instead. */
  baseUrl: string;
}

const PROMPT = 'Hello! What can you do?';

/** Single-quotes a value for a POSIX shell. */
const shellQuote = (value: string) => `'${value.replace(/'/g, `'\\''`)}'`;

/** Only what differs from the model's defaults goes on the wire; the system prompt when set. */
const getChangedParams = ({ settings, defaults }: SnippetInput) => {
  const changed: { temperature?: number; max_tokens?: number } = {};
  if (settings.params.temperature !== defaults.params.temperature) {
    changed.temperature = settings.params.temperature;
  }
  if (settings.params.max_tokens !== defaults.params.max_tokens) {
    changed.max_tokens = settings.params.max_tokens;
  }
  return changed;
};

const buildMessages = (settings: ChatSettings) => [
  ...(settings.systemPrompt ? [{ role: 'system', content: settings.systemPrompt }] : []),
  { role: 'user', content: PROMPT },
];

const buildBody = (input: SnippetInput) => ({
  model: toGatewayModelRef(input.model, input.adapter),
  messages: buildMessages(input.settings),
  ...getChangedParams(input),
});

const buildCli = (input: SnippetInput) => {
  const { settings, model, adapter } = input;
  const changed = getChangedParams(input);
  const lines = [
    `nemo chat -m ${shellQuote(toGatewayModelRef(model, adapter))} ${shellQuote(PROMPT)}`,
    `  --workspace ${model.workspace}`,
    ...(settings.systemPrompt ? [`  --system-message ${shellQuote(settings.systemPrompt)}`] : []),
    ...(changed.temperature !== undefined ? [`  --temperature ${changed.temperature}`] : []),
    ...(changed.max_tokens !== undefined ? [`  --max-tokens ${changed.max_tokens}`] : []),
  ];
  return lines.join(' \\\n');
};

const buildPython = (input: SnippetInput) => {
  const { model, baseUrl } = input;
  const body = JSON.stringify(buildBody(input), null, 4)
    .split('\n')
    .map((line, index) => (index === 0 ? line : `    ${line}`))
    .join('\n');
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
print(completion)`;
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
