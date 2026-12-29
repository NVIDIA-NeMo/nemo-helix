// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { InferenceParams, ModelEntity } from '@nemo/sdk/generated/platform/schema';
import { DEFAULT_CHAT_INFERENCE_PARAMS, mergeChatParams } from '@studio/components/chat/params';
import { useState } from 'react';

/** What the chat sends beyond the messages. Lasts as long as the chat, never saved to the model. */
export interface ChatSettings {
  params: InferenceParams;
  systemPrompt: string;
}

/** The model's saved prompt defaults, which the chat starts from and Reset returns to. */
export const getDefaultChatSettings = (model: ModelEntity): ChatSettings => {
  // The chat runtime only reads max_tokens, so fold a saved completion-token limit into it.
  const { max_completion_tokens, ...saved } = model.prompt?.inference_params ?? {};
  return {
    params: mergeChatParams(DEFAULT_CHAT_INFERENCE_PARAMS, {
      ...saved,
      max_tokens: max_completion_tokens ?? saved.max_tokens,
    }),
    systemPrompt: model.prompt?.system_prompt ?? '',
  };
};

/** Compares only what the chat sends: the system prompt, temperature and max tokens. */
export const areChatSettingsEqual = (a: ChatSettings, b: ChatSettings) =>
  a.systemPrompt === b.systemPrompt &&
  a.params.temperature === b.params.temperature &&
  a.params.max_tokens === b.params.max_tokens;

export interface ChatSettingsState {
  settings: ChatSettings;
  defaults: ChatSettings;
  isModified: boolean;
  setSettings: (next: ChatSettings) => void;
  reset: () => void;
}

/** The chat's settings, starting from the model's defaults. Key the caller by model to restart. */
export const useChatSettings = (model: ModelEntity): ChatSettingsState => {
  const [defaults] = useState(() => getDefaultChatSettings(model));
  const [settings, setSettings] = useState(defaults);

  return {
    settings,
    defaults,
    isModified: !areChatSettingsEqual(settings, defaults),
    setSettings,
    reset: () => setSettings(defaults),
  };
};
