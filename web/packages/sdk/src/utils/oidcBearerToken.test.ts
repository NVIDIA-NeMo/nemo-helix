// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { User } from 'oidc-client-ts';
import { getStoredOidcBearerToken, selectOidcBearerToken } from './oidcBearerToken';

const idTokenWithExpiry = (exp: number): string =>
  `eyJhbGciOiJSUzI1NiJ9.${btoa(JSON.stringify({ exp }))}.signature`;

const createUser = ({
  accessToken = 'access-token',
  idTokenExpiresAt = Math.floor(Date.now() / 1000) + 3600,
  idToken = idTokenWithExpiry(idTokenExpiresAt ?? 0),
  expiresAt = Math.floor(Date.now() / 1000) + 3600,
}: {
  accessToken?: string;
  idToken?: string;
  idTokenExpiresAt?: number | null;
  expiresAt?: number | null;
} = {}): User =>
  User.fromStorageString(
    JSON.stringify({
      access_token: accessToken,
      expires_at: expiresAt ?? undefined,
      id_token: idToken,
      profile: { sub: 'user-1', exp: idTokenExpiresAt ?? undefined },
      token_type: 'Bearer',
    })
  );

describe('selectOidcBearerToken', () => {
  it('does not return a token without a current OIDC user', () => {
    expect(selectOidcBearerToken(null)).toBeUndefined();
  });

  it('uses the access token by default and when explicitly configured', () => {
    expect(selectOidcBearerToken(createUser())).toBe('access-token');
    expect(selectOidcBearerToken(createUser(), 'access_token')).toBe('access-token');
  });

  it('selects the ID token when configured and requires that token', () => {
    const user = createUser();
    expect(selectOidcBearerToken(user, 'id_token')).toBe(user.id_token);
    expect(selectOidcBearerToken(createUser({ idToken: '' }), 'id_token')).toBeUndefined();
  });

  it('withholds an expired ID token while the access token is still valid', () => {
    const now = Math.floor(Date.now() / 1000);
    const user = createUser({ idTokenExpiresAt: now - 1, expiresAt: now + 3600 });

    expect(selectOidcBearerToken(user, 'id_token')).toBeUndefined();
    expect(selectOidcBearerToken(user, 'access_token')).toBe(user.access_token);
  });

  it('returns a valid ID token after the access token expires', () => {
    const now = Math.floor(Date.now() / 1000);
    const user = createUser({ idTokenExpiresAt: now + 3600, expiresAt: now - 1 });

    expect(selectOidcBearerToken(user, 'id_token')).toBe(user.id_token);
    expect(selectOidcBearerToken(user, 'access_token')).toBeUndefined();
  });

  it('withholds an ID token without a usable expiry', () => {
    const user = createUser({ idTokenExpiresAt: null });

    expect(selectOidcBearerToken(user, 'id_token')).toBeUndefined();
  });

  it('rejects an unsupported source', () => {
    expect(selectOidcBearerToken(createUser(), 'refresh_token')).toBeUndefined();
  });

  it('does not fall back to an ID token when the access token is missing', () => {
    expect(selectOidcBearerToken(createUser({ accessToken: '' }))).toBeUndefined();
  });

  it('does not fall back to an ID token when the access token has expired', () => {
    expect(
      selectOidcBearerToken(createUser({ expiresAt: Math.floor(Date.now() / 1000) - 1 }))
    ).toBeUndefined();
  });

  it('uses an opaque access token without expiry metadata', () => {
    expect(selectOidcBearerToken(createUser({ expiresAt: null }))).toBe('access-token');
  });

  it('withholds an access token whose expiry is the Unix epoch', () => {
    expect(selectOidcBearerToken(createUser({ expiresAt: 0 }))).toBeUndefined();
  });

  it('does not require an ID token for a valid access token', () => {
    expect(selectOidcBearerToken(createUser({ idToken: '' }))).toBe('access-token');
  });
});

describe('getStoredOidcBearerToken', () => {
  it('reads the current access token on every request, including after renewal', () => {
    const authority = 'https://auth.example.test';
    const clientId = 'MixedCaseClient';
    const key = `oidc.user:${authority}:${clientId}`;
    const storage = new Map<string, string>([[key, createUser().toStorageString()]]);
    const oidcStorage = {
      getItem: (storageKey: string) => storage.get(storageKey) ?? null,
      removeItem: (storageKey: string) => storage.delete(storageKey),
    };

    expect(getStoredOidcBearerToken({ authority, clientId, storage: oidcStorage })).toBe(
      'access-token'
    );
    const renewedUser = createUser({ accessToken: 'renewed-access' });
    storage.set(key, renewedUser.toStorageString());
    expect(getStoredOidcBearerToken({ authority, clientId, storage: oidcStorage })).toBe(
      'renewed-access'
    );
    expect(
      getStoredOidcBearerToken({
        authority,
        clientId,
        configuredSource: 'id_token',
        storage: oidcStorage,
      })
    ).toBe(renewedUser.id_token);
  });

  it('removes malformed storage and reports it without exposing the value', () => {
    const authority = 'https://auth.example.test';
    const clientId = 'studio-client';
    const key = `oidc.user:${authority}:${clientId}`;
    const storage = new Map<string, string>([[key, '{not-json']]);
    const onMalformedStorage = vi.fn();

    expect(
      getStoredOidcBearerToken({
        authority,
        clientId,
        storage: {
          getItem: (storageKey) => storage.get(storageKey) ?? null,
          removeItem: (storageKey) => storage.delete(storageKey),
        },
        onMalformedStorage,
      })
    ).toBeUndefined();
    expect(storage.has(key)).toBe(false);
    expect(onMalformedStorage).toHaveBeenCalledOnce();
  });
});
