// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { Adapter, InferenceParams, ModelEntity } from '@nemo/sdk/generated/platform/schema';
import { DEFAULT_CHAT_INFERENCE_PARAMS, mergeChatParams } from '@studio/components/chat/params';
import { useCallback, useMemo, useState } from 'react';

/** What a gut-check chat sends beyond the messages. Held for the session, never saved to the model. */
export interface ChatSettings {
  params: InferenceParams;
  systemPrompt: string;
}

/** The model's saved prompt defaults, which the panel starts from and Reset returns to. */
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

export const areChatSettingsEqual = (a: ChatSettings, b: ChatSettings) =>
  a.systemPrompt === b.systemPrompt &&
  a.params.temperature === b.params.temperature &&
  a.params.max_tokens === b.params.max_tokens;

const storageKey = (model: ModelEntity, adapter: Adapter | null) =>
  `model-chat-settings:${model.workspace}/${model.name}:${adapter?.name ?? ''}`;

const readStored = (key: string): ChatSettings | undefined => {
  try {
    const raw = window.sessionStorage.getItem(key);
    return raw ? (JSON.parse(raw) as ChatSettings) : undefined;
  } catch {
    return undefined;
  }
};

const writeStored = (key: string, value: ChatSettings | undefined) => {
  try {
    if (value) window.sessionStorage.setItem(key, JSON.stringify(value));
    else window.sessionStorage.removeItem(key);
  } catch {
    // Storage can be unavailable (private mode, quota); the settings then last for the page.
  }
};

export interface UseChatSettingsResult {
  settings: ChatSettings;
  defaults: ChatSettings;
  isModified: boolean;
  setSettings: (next: ChatSettings) => void;
  reset: () => void;
}

/**
 * The chat's params and system prompt, kept per model and adapter in `sessionStorage` so they
 * survive tab switches and navigation but not the browser tab.
 */
export const useChatSettings = (
  model: ModelEntity,
  adapter: Adapter | null
): UseChatSettingsResult => {
  const key = storageKey(model, adapter);
  const defaults = useMemo(() => getDefaultChatSettings(model), [model]);
  const [settings, setState] = useState<ChatSettings>(() => readStored(key) ?? defaults);

  const setSettings = useCallback(
    (next: ChatSettings) => {
      setState(next);
      writeStored(key, next);
    },
    [key]
  );
  const reset = useCallback(() => {
    setState(defaults);
    writeStored(key, undefined);
  }, [key, defaults]);

  return {
    settings,
    defaults,
    isModified: !areChatSettingsEqual(settings, defaults),
    setSettings,
    reset,
  };
};
