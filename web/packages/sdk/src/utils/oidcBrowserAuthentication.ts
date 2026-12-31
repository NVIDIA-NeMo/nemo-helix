// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { readEnv } from '@nemo/runtime-config';
import type { OidcBearerTokenSource } from './oidcBearerToken';
import { resolveBrowserBaseUrl } from './url';

export type OidcServerSessionClient = 'public' | 'confidential';

export const STUDIO_SOURCE_HEADER = 'X-Source';
export const STUDIO_SOURCE_VALUE = 'NeMo Studio';
const AUTH_DISCOVERY_TIMEOUT_MS = 5_000;

export interface OidcServerSessionProfile {
  issuer: string;
  clientId: string;
}

export interface OidcDirectProfile extends OidcServerSessionProfile {
  bearerTokenSource: OidcBearerTokenSource;
  scopes?: string;
  scopePrefix?: string;
  authorizationEndpoint?: string;
  tokenEndpoint?: string;
}

export interface OidcBrowserAuthentication {
  authEnabled: boolean;
  directProfile?: OidcDirectProfile;
  serverSessionClient?: OidcServerSessionClient;
  serverSessionProfile?: OidcServerSessionProfile;
}

export class OidcBrowserAuthenticationError extends Error {
  constructor(
    message: string,
    readonly status?: number
  ) {
    super(message);
    this.name = 'OidcBrowserAuthenticationError';
  }
}

export class OidcBrowserAuthenticationTimeoutError extends OidcBrowserAuthenticationError {
  constructor(timeoutMs: number, cause: unknown) {
    super(`Auth discovery timed out after ${timeoutMs}ms`);
    this.cause = cause;
    this.name = 'OidcBrowserAuthenticationTimeoutError';
  }
}

export const isRetryableOidcBrowserAuthenticationError = (error: unknown): boolean => {
  if (error instanceof OidcBrowserAuthenticationTimeoutError) {
    return false;
  }
  if (error instanceof OidcBrowserAuthenticationError) {
    return error.status === undefined || error.status >= 500;
  }
  return error instanceof TypeError;
};

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null;

const hasClientId = (value: unknown, clientId: string | undefined): boolean =>
  clientId !== undefined && clientId !== '' && isRecord(value) && value.client_id === clientId;

const isDefaultClient = (value: unknown): boolean => isRecord(value) && value.default === true;

const isConfidentialClient = (value: unknown): boolean =>
  isRecord(value) &&
  value.name === 'confidential' &&
  value.client_authentication === 'client_secret_basic';

const isServerSessionPublicClient = (value: unknown): boolean =>
  isRecord(value) &&
  value.name === 'public' &&
  value.client_authentication === 'public' &&
  value.server_side_sessions === true;

const serverSessionAuthenticationForClient = (
  client: unknown
): OidcBrowserAuthentication | undefined => {
  const serverSessionClient = isConfidentialClient(client)
    ? 'confidential'
    : isServerSessionPublicClient(client)
      ? 'public'
      : undefined;
  if (!serverSessionClient) {
    return undefined;
  }

  const authentication: OidcBrowserAuthentication = { authEnabled: true, serverSessionClient };
  if (
    isRecord(client) &&
    typeof client.issuer === 'string' &&
    typeof client.client_id === 'string'
  ) {
    authentication.serverSessionProfile = { issuer: client.issuer, clientId: client.client_id };
  }
  return authentication;
};

const nonEmptyString = (value: unknown): string | undefined =>
  typeof value === 'string' && value.length > 0 ? value : undefined;

const directProfileForClient = (
  client: unknown,
  defaultIssuer: unknown
): OidcDirectProfile | undefined => {
  if (!isRecord(client) || client.name !== 'public' || client.client_authentication !== 'public') {
    return undefined;
  }
  const issuer = nonEmptyString(client.issuer) ?? nonEmptyString(defaultIssuer);
  const clientId = nonEmptyString(client.client_id);
  if (!issuer || !clientId) {
    return undefined;
  }
  return {
    issuer,
    clientId,
    bearerTokenSource: client.bearer_token_source === 'id_token' ? 'id_token' : 'access_token',
    scopes: nonEmptyString(client.default_scopes),
    scopePrefix: nonEmptyString(client.scope_prefix),
    authorizationEndpoint: nonEmptyString(client.authorization_endpoint),
    tokenEndpoint: nonEmptyString(client.token_endpoint),
  };
};

export const parseOidcBrowserAuthentication = (
  value: unknown,
  preferredClientId?: string,
  preferredIssuer?: string
): OidcBrowserAuthentication => {
  if (!isRecord(value) || typeof value.auth_enabled !== 'boolean') {
    throw new Error('Auth discovery response was invalid');
  }
  if (!value.auth_enabled || value.oidc == null) {
    return { authEnabled: value.auth_enabled };
  }
  if (!isRecord(value.oidc) || !Array.isArray(value.oidc.clients)) {
    throw new Error('OIDC discovery response was invalid');
  }

  const clients: unknown[] = value.oidc.clients;
  const preferredClients = clients.filter((client) => hasClientId(client, preferredClientId));
  const matches = preferredIssuer
    ? preferredClients.filter(
        (client) =>
          isRecord(client) && (client.issuer === undefined || client.issuer === preferredIssuer)
      )
    : preferredClients;
  if (preferredClients.length > 0 && matches.length !== 1) {
    throw new Error('Configured OIDC client ID and issuer must identify exactly one profile');
  }
  const selectedClient =
    matches[0] ?? clients.find(isDefaultClient) ?? (clients.length === 1 ? clients[0] : undefined);
  const serverSessionAuthentication = serverSessionAuthenticationForClient(selectedClient);
  if (serverSessionAuthentication) {
    return serverSessionAuthentication;
  }

  const directProfile = directProfileForClient(selectedClient, value.oidc.issuer);
  return directProfile ? { authEnabled: true, directProfile } : { authEnabled: true };
};

const fetchDiscovery = async (url: string): Promise<Response> => {
  try {
    return await fetch(url, {
      credentials: 'omit',
      cache: 'no-store',
      signal: AbortSignal.timeout(AUTH_DISCOVERY_TIMEOUT_MS),
    });
  } catch (error) {
    if (error instanceof DOMException && error.name === 'TimeoutError') {
      throw new OidcBrowserAuthenticationTimeoutError(AUTH_DISCOVERY_TIMEOUT_MS, error);
    }
    throw error;
  }
};

export const readConfiguredDirectProfile = (): OidcDirectProfile | undefined => {
  const issuer = readEnv('VITE_AUTH_AUTHORITY');
  const clientId = readEnv('VITE_AUTH_CLIENT_ID');
  if (!issuer || !clientId) {
    return undefined;
  }
  return {
    issuer,
    clientId,
    bearerTokenSource:
      readEnv('VITE_AUTH_BEARER_TOKEN_SOURCE') === 'id_token' ? 'id_token' : 'access_token',
    scopes: readEnv('VITE_AUTH_SCOPES'),
    scopePrefix: readEnv('VITE_AUTH_SCOPE_PREFIX'),
  };
};

const readConfiguredAuthentication = (): OidcBrowserAuthentication | undefined => {
  const mode = readEnv('VITE_AUTH_MODE');
  if (mode === 'disabled') {
    return { authEnabled: false };
  }
  if (mode === 'direct') {
    const directProfile = readConfiguredDirectProfile();
    return directProfile ? { authEnabled: true, directProfile } : undefined;
  }
  if (mode === 'public' || mode === 'confidential') {
    const issuer = readEnv('VITE_AUTH_AUTHORITY');
    const clientId = readEnv('VITE_AUTH_CLIENT_ID');
    if (issuer && clientId) {
      return {
        authEnabled: true,
        serverSessionClient: mode,
        serverSessionProfile: { issuer, clientId },
      };
    }
  }
  return undefined;
};

const resolveOidcBrowserAuthentication = async (): Promise<OidcBrowserAuthentication> => {
  const configured = readConfiguredAuthentication();
  if (configured) {
    return configured;
  }

  const baseUrl = resolveBrowserBaseUrl(readEnv('VITE_PLATFORM_BASE_URL'));
  const response = await fetchDiscovery(`${baseUrl}/apis/auth/discovery`);
  if (!response.ok && response.status !== 404) {
    throw new OidcBrowserAuthenticationError(
      `Auth discovery failed with status ${response.status}`,
      response.status
    );
  }
  const authentication: OidcBrowserAuthentication =
    response.status === 404
      ? { authEnabled: false }
      : parseOidcBrowserAuthentication(
          await response.json(),
          readEnv('VITE_AUTH_CLIENT_ID'),
          readEnv('VITE_AUTH_AUTHORITY')
        );
  if (authentication.directProfile || authentication.serverSessionClient) {
    return authentication;
  }

  const directProfile = readConfiguredDirectProfile();
  return directProfile ? { authEnabled: true, directProfile } : authentication;
};

let discoveryRequest: Promise<OidcBrowserAuthentication> | undefined;

export const getOidcBrowserAuthentication = (): Promise<OidcBrowserAuthentication> => {
  discoveryRequest ??= resolveOidcBrowserAuthentication().catch((error: unknown) => {
    discoveryRequest = undefined;
    throw error;
  });
  return discoveryRequest;
};

export const withOidcServerSessionRequest = async (
  init?: RequestInit,
  authentication?: OidcBrowserAuthentication
): Promise<RequestInit | undefined> => {
  const resolvedAuthentication = authentication ?? (await getOidcBrowserAuthentication());
  if (!resolvedAuthentication.serverSessionClient) {
    return init;
  }

  const headers = new Headers(init?.headers);
  headers.delete('Authorization');
  headers.set(STUDIO_SOURCE_HEADER, STUDIO_SOURCE_VALUE);
  return { ...init, credentials: 'include', headers };
};
