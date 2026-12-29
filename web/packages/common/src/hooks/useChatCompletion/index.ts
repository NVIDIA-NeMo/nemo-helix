// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { ReasoningSetting } from '@nemo/common/src/components/ReasoningSelect';
import { ChatMissingModelError } from '@nemo/common/src/constants/chat';
import type { ChatCompletionRequestReturn } from '@nemo/common/src/types/chat';
import { getInferenceClient, getInferenceHeaders } from '@nemo/common/src/utils/inferenceClient';
import { readEnv } from '@nemo/runtime-config';
import { selectOidcBearerToken } from '@nemo/sdk/src/utils/oidcBearerToken';
import { useMutation, type UseMutationOptions } from '@tanstack/react-query';
import type { ChatCompletion, ChatCompletionCreateParams } from 'openai/resources/index.mjs';
import { useAuth } from 'react-oidc-context';

export type UseChatCompletionParams = ChatCompletionCreateParams & {
  reasoning?: ReasoningSetting;
  workspace?: string;
  baseURL?: string;
  accessToken?: string;
  signal?: AbortSignal;
  extraHeaders?: Record<string, string>;
};

export type UseChatCompletionOptions = Omit<
  UseMutationOptions<ChatCompletionRequestReturn, Error, UseChatCompletionParams>,
  'mutationFn'
>;

export const createChatCompletion = async (
  props: UseChatCompletionParams
): Promise<ChatCompletionRequestReturn> => {
  const {
    model,
    workspace,
    baseURL,
    max_tokens,
    messages,
    stream,
    accessToken,
    signal,
    extraHeaders,
    ...moreOptions
  } = props;
  if (!model) {
    throw new ChatMissingModelError();
  }

  const client = getInferenceClient({ model, workspace, baseURL });

  const request = client.chat.completions.create(
    {
      model,
      max_tokens,
      messages,
      stream,
      ...moreOptions,
    },
    {
      headers: getInferenceHeaders({ accessToken, extraHeaders }),
      signal,
    }
  );

  if (stream) {
    const response = await request.asResponse();
    const contentType = response.headers.get('content-type')?.toLowerCase() ?? '';
    if (contentType.includes('json')) {
      return (await response.json()) as ChatCompletion;
    }
  }

  return request;
};

/**
 * Return a useMutation object for creating a chat completion using the NIM Proxy microservice.
 * This hook differs from `useChat` in that this hook only simply creates a chat completion response using OpenAI's SDK.
 * This hook does not manage state using the chat provider.
 *
 * @returns {Stream<ChatCompletionChunk> | ChatCompletion} A chat stream or a chat completion. If using a stream, use a combination of
 * useState and useEffect to update the view as the stream chunks arrive.
 * ex. ```
 * if (stream instanceof Stream) {
        for await (const chunk of stream) {
          const content = chunk.choices[0].delta.content ?? '';
          setAnswer((prevAnswer) => prevAnswer + content);
        }
      }
 * ```
 */
export const useChatCompletion = (mutationOptions?: UseChatCompletionOptions) => {
  const auth = useAuth();
  const bearerToken = selectOidcBearerToken(auth?.user, readEnv('VITE_AUTH_BEARER_TOKEN_SOURCE'));
  return useMutation({
    ...mutationOptions,
    mutationFn: (params: UseChatCompletionParams) =>
      createChatCompletion({ accessToken: bearerToken, ...params }),
  });
};
