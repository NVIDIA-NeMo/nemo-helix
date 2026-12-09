// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import qs from 'qs';

import { platformFetch } from './platformRequest';

export interface StreamRequest {
  url: string;
  method: string;
  headers?: Record<string, string>;
  params?: Record<string, unknown>;
  data?: unknown;
  signal?: AbortSignal;
}

export interface StreamRequestOptions {
  headers?: Record<string, string>;
}

// Orval mutator for streaming endpoints: axios buffers the whole body in the browser.
// eslint-disable-next-line @typescript-eslint/no-unused-vars -- generated calls pass the frame type
export const streamFetch = async <_TFrame = unknown>(
  { url, method, headers, params, data, signal }: StreamRequest,
  options?: StreamRequestOptions
): Promise<Response> => {
  const query = params ? qs.stringify(params, { indices: false, addQueryPrefix: true }) : '';
  return platformFetch(`${url}${query}`, {
    method,
    headers: { ...headers, ...options?.headers },
    body: data === undefined ? undefined : JSON.stringify(data),
    signal,
  });
};
