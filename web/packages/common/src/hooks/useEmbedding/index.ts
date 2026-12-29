// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ChatMissingModelError } from '@nemo/common/src/constants/chat';
import { getInferenceClient, getInferenceHeaders } from '@nemo/common/src/utils/inferenceClient';
import { readEnv } from '@nemo/runtime-config';
import { selectOidcBearerToken } from '@nemo/sdk/src/utils/oidcBearerToken';
import { useMutation } from '@tanstack/react-query';
import { BadRequestError } from 'openai';
import type { CreateEmbeddingResponse } from 'openai/resources/index.mjs';
import { useAuth } from 'react-oidc-context';

export interface CreateEmbeddingParams {
  model: string;
  input: string;
  workspace?: string;
  baseURL?: string;
  accessToken?: string;
  signal?: AbortSignal;
  extraHeaders?: Record<string, string>;
}

export const createEmbedding = async ({
  model,
  input,
  workspace,
  baseURL,
  accessToken,
  signal,
  extraHeaders,
}: CreateEmbeddingParams): Promise<CreateEmbeddingResponse> => {
  if (!model) {
    throw new ChatMissingModelError();
  }
  const { embeddings } = getInferenceClient({ model, workspace, baseURL });
  const options = { headers: getInferenceHeaders({ accessToken, extraHeaders }), signal };
  const body = { model, input, encoding_format: 'float' as const };
  const queryBody = { ...body, input_type: 'query' };
  try {
    return await embeddings.create(queryBody, options);
  } catch (error) {
    if (!(error instanceof BadRequestError)) {
      throw error;
    }
    return embeddings.create(body, options).catch(() => {
      throw error;
    });
  }
};

export const useEmbedding = () => {
  const auth = useAuth();
  const bearerToken = selectOidcBearerToken(auth?.user, readEnv('VITE_AUTH_BEARER_TOKEN_SOURCE'));
  return useMutation({
    mutationFn: (params: CreateEmbeddingParams) =>
      createEmbedding({ accessToken: bearerToken, ...params }),
  });
};
