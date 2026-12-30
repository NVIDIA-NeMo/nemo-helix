// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { PluginToast } from '@agent-hardener/host';
import { isAxiosError } from 'axios';

const fieldErrors = (detail: unknown[]): string =>
  detail
    .map((item) => {
      const { loc, msg } = (item ?? {}) as { loc?: unknown[]; msg?: unknown };
      const field = (loc ?? []).filter((part) => part !== 'body').join('.');
      return field ? `${field}: ${String(msg)}` : String(msg);
    })
    .join('; ');

/**
 * Why an API call failed: the backend's `detail` when it sent one, else the response body, else the network
 * failure, else `fallback`. `isAxiosError`, not `instanceof`: the plugin bundles its own axios.
 */
export const apiErrorMessage = (error: unknown, fallback: string): string => {
  if (!isAxiosError(error)) {return (error instanceof Error ? error.message : String(error ?? '')) || fallback;}
  const data: unknown = error.response?.data;
  const detail = (data as { detail?: unknown } | undefined)?.detail;
  if (typeof detail === 'string' && detail) {return detail;}
  if (Array.isArray(detail) && detail.length) {return fieldErrors(detail);}
  if (typeof data === 'string' && data.trim()) {return data;}
  if (!error.response) {return [error.code && `[${error.code}]`, error.message].filter(Boolean).join(' ');}
  return fallback;
};

const statusLine = (error: unknown): string | undefined =>
  isAxiosError(error) && error.response
    ? `${error.response.status} ${error.response.statusText || error.message}`.trim()
    : undefined;

/** "<label>: <reason>": the reason as `apiErrorMessage` gives it, or the HTTP status when the API sent none. */
export const describeApiError = (label: string, error: unknown): string =>
  `${label}: ${apiErrorMessage(error, statusLine(error) ?? 'no reason given')}`;

/**
 * Runs an API call and rethrows its failure as a plain `Error` carrying the backend's reason. For callbacks
 * whose errors Studio's shared modals report: they read the reason off an `AxiosError` with `instanceof`, which
 * this plugin's own axios never matches, so they would show only "Request failed with status code …".
 */
export const rethrowApiError = async <T>(label: string, call: () => Promise<T>): Promise<T> => {
  try {
    return await call();
  } catch (error) {
    throw new Error(describeApiError(label, error), { cause: error });
  }
};

/** An `onError` / `catch` handler that toasts the failure with its backend reason. */
export const toastApiError =
  (toast: PluginToast, label: string) =>
  (error: unknown): void =>
    toast.error(describeApiError(label, error));
