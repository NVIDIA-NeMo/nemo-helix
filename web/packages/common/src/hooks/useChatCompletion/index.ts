// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { ReasoningSetting } from '@nemo/common/src/components/ReasoningSelect';
import {
  AGENT_SESSION_ID_HEADER,
  ChatMissingModelError,
  CHAT_CORS_HEADERS,
} from '@nemo/common/src/constants/chat';
import { PLATFORM_BASE_URL } from '@nemo/common/src/constants/environment';
import type { ChatCompletionRequestReturn } from '@nemo/common/src/types/chat';
import { ADAPTERS_INFIX } from '@nemo/common/src/utils/models';
import { readEnv } from '@nemo/runtime-config';
import { getGatewayProxyGetQueryKey } from '@nemo/sdk/generated/platform/inference-gateway';
import { selectOidcBearerToken } from '@nemo/sdk/src/utils/oidcBearerToken';
import { platformFetch } from '@nemo/sdk/src/utils/platformRequest';
import { useMutation, type UseMutationOptions } from '@tanstack/react-query';
import OpenAI from 'openai';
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

// Cache clients by baseURL to avoid creating new instances on every request
const clientCache = new Map<string, OpenAI>();

const getClient = (baseURL: string): OpenAI => {
  if (!clientCache.has(baseURL)) {
    clientCache.set(
      baseURL,
      new OpenAI({
        apiKey: '',
        baseURL,
        dangerouslyAllowBrowser: true,
        fetch: platformFetch,
      })
    );
  }
  return clientCache.get(baseURL)!;
};

const ALLOWED_EXTRA_HEADER_NAMES = new Set([AGENT_SESSION_ID_HEADER.toLowerCase()]);

const allowedExtraHeaders = (headers?: Record<string, string>): Record<string, string> =>
  Object.fromEntries(
    Object.entries(headers ?? {}).filter(([name]) =>
      ALLOWED_EXTRA_HEADER_NAMES.has(name.toLowerCase())
    )
  );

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

  let resolvedBaseURL = baseURL;
  if (!resolvedBaseURL && workspace) {
    // A LoRA composite `base&adapters/{ws}/{name}` can't go in the URL: auth's route
    // matcher reads `{name}` as one segment, so the extra slashes 403 the request.
    // Route on the base model and let the gateway read the adapter from body.model.
    const routeName = model.split(ADAPTERS_INFIX)[0];
    resolvedBaseURL =
      PLATFORM_BASE_URL + getGatewayProxyGetQueryKey(workspace, routeName, 'v1/')[0];
  } else if (!resolvedBaseURL) {
    throw new Error('Unable to resolve client base URL');
  }

  if (!accessToken) {
    console.warn('Warning: No access token provided. Authentication may be required.');
  }

  const client = getClient(resolvedBaseURL);

  const request = client.chat.completions.create(
    {
      model,
      max_tokens,
      messages,
      stream,
      ...moreOptions,
    },
    {
      headers: {
        ...allowedExtraHeaders(extraHeaders),
        ...CHAT_CORS_HEADERS,
        ...(accessToken ? { Authorization: `Bearer ${accessToken}` } : {}),
      },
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
