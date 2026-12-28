// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { AGENT_SESSION_ID_HEADER, CHAT_CORS_HEADERS } from '@nemo/common/src/constants/chat';
import { PLATFORM_BASE_URL } from '@nemo/common/src/constants/environment';
import { ADAPTERS_INFIX } from '@nemo/common/src/utils/models';
import { getGatewayProxyGetQueryKey } from '@nemo/sdk/generated/platform/inference-gateway';
import { platformFetch } from '@nemo/sdk/src/utils/platformRequest';
import OpenAI from 'openai';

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

interface InferenceClientOptions {
  model: string;
  workspace?: string;
  baseURL?: string;
}

export const getInferenceClient = ({
  model,
  workspace,
  baseURL,
}: InferenceClientOptions): OpenAI => {
  if (baseURL) {
    return getClient(baseURL);
  }
  if (!workspace) {
    throw new Error('Unable to resolve client base URL');
  }
  // A LoRA composite `base&adapters/{ws}/{name}` can't go in the URL: auth's route
  // matcher reads `{name}` as one segment, so the extra slashes 403 the request.
  // Route on the base model and let the gateway read the adapter from body.model.
  const routeName = model.split(ADAPTERS_INFIX)[0];
  return getClient(PLATFORM_BASE_URL + getGatewayProxyGetQueryKey(workspace, routeName, 'v1/')[0]);
};

const ALLOWED_EXTRA_HEADER_NAMES = new Set([AGENT_SESSION_ID_HEADER.toLowerCase()]);

const allowedExtraHeaders = (headers?: Record<string, string>): Record<string, string> =>
  Object.fromEntries(
    Object.entries(headers ?? {}).filter(([name]) =>
      ALLOWED_EXTRA_HEADER_NAMES.has(name.toLowerCase())
    )
  );

interface InferenceHeadersOptions {
  accessToken?: string;
  extraHeaders?: Record<string, string>;
}

export const getInferenceHeaders = ({
  accessToken,
  extraHeaders,
}: InferenceHeadersOptions): Record<string, string | null> => {
  if (!accessToken) {
    console.warn('Warning: No access token provided. Authentication may be required.');
  }
  return {
    ...allowedExtraHeaders(extraHeaders),
    ...CHAT_CORS_HEADERS,
    ...(accessToken ? { Authorization: `Bearer ${accessToken}` } : {}),
  };
};
