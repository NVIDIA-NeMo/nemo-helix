// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { Adapter, ModelEntity } from '@nemo/sdk/generated/platform/schema';
import { getDefaultChatSettings } from '@studio/components/ModelChatCodePanel/chatSettings';
import {
  buildSnippet,
  type SnippetInput,
} from '@studio/components/ModelChatCodePanel/codeSnippets';

const model = { name: 'my-model', workspace: 'ws' } as ModelEntity;
const adapter = { name: 'my-lora', workspace: 'ws' } as Adapter;
const settings = { systemPrompt: '', params: { temperature: 0.4, max_tokens: 256 } };

const input = (overrides: Partial<SnippetInput> = {}): SnippetInput => ({
  model,
  adapter: null,
  settings,
  baseUrl: 'http://localhost:8080',
  ...overrides,
});

describe('buildSnippet', () => {
  it('names the model with its workspace and no separate --workspace', () => {
    const cli = buildSnippet('cli', input());

    expect(cli).toContain(`nemo chat -m 'ws/my-model' 'Hello! What can you do?'`);
    expect(cli).not.toContain('--workspace');
  });

  it('sends an adapter as the composite the gateway resolves', () => {
    const body = buildSnippet('curl', input({ adapter }));

    expect(body).toContain('"model": "ws/my-model&adapters/ws/my-lora"');
  });

  it('sends the params the chat sends, including the saved defaults', () => {
    const saved = getDefaultChatSettings({
      ...model,
      prompt: { inference_params: { temperature: 0.2, max_tokens: 64 } },
    } as ModelEntity);

    expect(buildSnippet('cli', input({ settings: saved }))).toContain(
      `--temperature 0.2 \\\n  --max-tokens 64`
    );
    for (const language of ['python', 'curl'] as const) {
      const snippet = buildSnippet(language, input({ settings: saved }));
      expect(snippet).toContain('"temperature": 0.2');
      expect(snippet).toContain('"max_tokens": 64');
    }
  });

  it('carries the system prompt into every language', () => {
    const withPrompt = { ...settings, systemPrompt: "Don't guess." };

    expect(buildSnippet('cli', input({ settings: withPrompt }))).toContain(
      `--system-message 'Don'\\''t guess.'`
    );
    for (const language of ['python', 'curl'] as const) {
      expect(buildSnippet(language, input({ settings: withPrompt }))).toContain('"role": "system"');
    }
  });

  it('posts to the workspace OpenAI route of the gateway', () => {
    expect(buildSnippet('curl', input())).toContain(
      "'http://localhost:8080/apis/inference-gateway/v2/workspaces/ws/openai/-/v1/chat/completions'"
    );
    expect(buildSnippet('python', input())).toContain('trailing_uri="v1/chat/completions"');
  });
});
