// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { ThreadMessageLike } from '@assistant-ui/react';
import { toEmbeddingCompletion } from '@nemo/common/src/components/AssistantChat/embeddingCompletion';
import {
  getMessageText,
  getOpenAIMessages,
} from '@nemo/common/src/components/AssistantChat/messageUtils';
import type {
  AssistantChatProps,
  ExtraHeaders,
} from '@nemo/common/src/components/AssistantChat/types';
import { useChatCompletion } from '@nemo/common/src/hooks/useChatCompletion';
import { useEmbedding } from '@nemo/common/src/hooks/useEmbedding';
import type { ChatCompletionRequestReturn } from '@nemo/common/src/types/chat';
import { MODEL_TYPE_TRAITS, type ModelType } from '@nemo/common/src/utils/modelType';
import { useCallback } from 'react';

interface ModelRequest extends Pick<
  AssistantChatProps,
  'model' | 'workspace' | 'baseURL' | 'promptData' | 'reasoning' | 'tools'
> {
  extraHeaders?: ExtraHeaders;
  conversation: readonly ThreadMessageLike[];
  signal: AbortSignal;
}

type SendModelRequest = (request: ModelRequest) => Promise<ChatCompletionRequestReturn>;

export const useModelRequest = (modelType: ModelType): SendModelRequest => {
  const { mutateAsync: createChatCompletion } = useChatCompletion();
  const { mutateAsync: createEmbedding } = useEmbedding();

  return useCallback(
    (request) => {
      const senders: Record<ModelType, SendModelRequest> = {
        chat: ({ conversation, promptData, tools, ...target }) =>
          createChatCompletion({
            ...target,
            messages: getOpenAIMessages(conversation, promptData?.system_prompt),
            max_tokens: promptData?.inference_params?.max_tokens,
            temperature: promptData?.inference_params?.temperature,
            stream: true,
            stream_options: { include_usage: true },
            tools: tools?.length ? tools : undefined,
          }),
        embedding: async ({ conversation, model, workspace, baseURL, extraHeaders, signal }) => {
          const latest = conversation.findLast(({ role }) => role === 'user');
          const input = latest ? getMessageText(latest) : '';
          return toEmbeddingCompletion(
            await createEmbedding({ model, workspace, baseURL, extraHeaders, signal, input })
          );
        },
        reranking: async () => {
          throw new Error(MODEL_TYPE_TRAITS.reranking.unsupportedReason);
        },
      };
      return senders[modelType](request);
    },
    [createChatCompletion, createEmbedding, modelType]
  );
};
