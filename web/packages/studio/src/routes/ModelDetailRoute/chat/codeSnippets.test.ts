// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { Adapter, ModelEntity } from '@nemo/sdk/generated/platform/schema';
import { getDefaultChatSettings } from '@studio/routes/ModelDetailRoute/chat/chatSettings';
import { buildSnippet, type SnippetInput } from '@studio/routes/ModelDetailRoute/chat/codeSnippets';

const model = { name: 'my-model', workspace: 'ws' } as ModelEntity;
const adapter = { name: 'my-lora', workspace: 'ws' } as Adapter;
const defaults = getDefaultChatSettings(model);

const input = (overrides: Partial<SnippetInput> = {}): SnippetInput => ({
  model,
  adapter: null,
  settings: defaults,
  defaults,
  baseUrl: 'http://localhost:8080',
  ...overrides,
});

describe('buildSnippet', () => {
  it('names the model with its workspace and leaves default params off', () => {
    const cli = buildSnippet('cli', input());

    expect(cli).toBe(`nemo chat -m 'ws/my-model' 'Hello! What can you do?'`);
    expect(cli).not.toContain('--workspace');
  });

  it('sends an adapter as the composite the gateway resolves', () => {
    const body = buildSnippet('curl', input({ adapter }));

    expect(body).toContain('"model": "ws/my-model&adapters/ws/my-lora"');
  });

  it('carries changed params and the system prompt into every language', () => {
    const settings = {
      systemPrompt: "Don't guess.",
      params: { ...defaults.params, temperature: 0.2 },
    };

    expect(buildSnippet('cli', input({ settings }))).toContain(
      `--system-message 'Don'\\''t guess.' \\\n  --temperature 0.2`
    );
    for (const language of ['python', 'curl'] as const) {
      const snippet = buildSnippet(language, input({ settings }));
      expect(snippet).toContain('"temperature": 0.2');
      expect(snippet).toContain('"role": "system"');
      expect(snippet).not.toContain('max_tokens');
    }
  });

  it('posts to the workspace OpenAI route of the gateway', () => {
    expect(buildSnippet('curl', input())).toContain(
      "'http://localhost:8080/apis/inference-gateway/v2/workspaces/ws/openai/-/v1/chat/completions'"
    );
    expect(buildSnippet('python', input())).toContain('trailing_uri="v1/chat/completions"');
  });
});
