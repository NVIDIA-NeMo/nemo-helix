// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { User } from 'oidc-client-ts';

// JavaScript Date limits timestamps to 8.64e15 milliseconds from the epoch.
const MAX_DATE_TIMESTAMP_SECONDS = 8.64e15 / 1_000;

export type OidcBearerTokenSource = 'access_token' | 'id_token';

interface OidcUserStorage {
  getItem(key: string): string | null;
  removeItem(key: string): void;
}

const parseBearerTokenSource = (
  configuredSource: string | undefined
): OidcBearerTokenSource | undefined => {
  if (!configuredSource) return 'access_token';
  if (configuredSource === 'access_token' || configuredSource === 'id_token') {
    return configuredSource;
  }
  return undefined;
};

interface OidcBearerTokenStatus {
  token: string | undefined;
  expiresAtMs: number | undefined;
  isExpired: boolean;
}

export const getOidcBearerTokenStatus = (
  user: User | null | undefined,
  configuredSource?: string
): OidcBearerTokenStatus => {
  const source = parseBearerTokenSource(configuredSource);
  const token = source ? user?.[source] : undefined;
  const idTokenExpiry = token && source === 'id_token' ? user?.profile?.exp : undefined;
  const expiresAt =
    source === 'access_token'
      ? user?.expires_at
      : typeof idTokenExpiry === 'number' &&
          idTokenExpiry > 0 &&
          idTokenExpiry <= MAX_DATE_TIMESTAMP_SECONDS
        ? idTokenExpiry
        : undefined;
  const expiresAtMs = expiresAt === undefined ? undefined : expiresAt * 1000;
  const isExpired = expiresAtMs !== undefined && Date.now() >= expiresAtMs;
  const isUsable = !isExpired && (source !== 'id_token' || expiresAtMs !== undefined);

  return { token: isUsable ? token || undefined : undefined, expiresAtMs, isExpired };
};

export const selectOidcBearerToken = (
  user: User | null | undefined,
  configuredSource?: string
): string | undefined => getOidcBearerTokenStatus(user, configuredSource).token;

export const getStoredOidcBearerToken = ({
  authority,
  clientId,
  configuredSource,
  storage,
  onMalformedStorage,
}: {
  authority: string | undefined;
  clientId: string | undefined;
  configuredSource?: string;
  storage: OidcUserStorage | undefined;
  onMalformedStorage?: () => void;
}): string | undefined => {
  if (!authority || !clientId || !storage) return undefined;

  const oidcStorageKey = `oidc.user:${authority}:${clientId}`;
  const oidcStorage = storage.getItem(oidcStorageKey);
  if (!oidcStorage) return undefined;

  try {
    return selectOidcBearerToken(User.fromStorageString(oidcStorage), configuredSource);
  } catch {
    storage.removeItem(oidcStorageKey);
    onMalformedStorage?.();
    return undefined;
  }
};
