// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useToast } from '@nemo/common/src/providers/toast/useToast';
import {
  getOidcBrowserAuthentication,
  isRetryableOidcBrowserAuthenticationError,
  type OidcBrowserAuthentication,
  type OidcServerSessionClient,
  type OidcServerSessionProfile,
  withOidcServerSessionRequest,
} from '@nemo/sdk/src/utils/oidcBrowserAuthentication';
import {
  AUTH_AUTHORITY,
  AUTH_CLIENT_ID,
  BASE_URL,
  PLATFORM_BASE_URL,
} from '@studio/constants/environment';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useCallback } from 'react';
import { useAuth } from 'react-oidc-context';

export interface WebSession {
  id: string;
  email?: string | null;
  groups: string[];
  account_id: string;
  authz_aliases: string[];
}

interface WebSessionState {
  session: WebSession | undefined;
  serverSessionClient: OidcServerSessionClient | undefined;
  serverSessionProfile?: OidcServerSessionProfile;
  isServerSession: boolean;
  isAuthenticated: boolean;
  requiresSignIn: boolean;
  isLoading: boolean;
  isError: boolean;
  authEnabled: boolean;
}

export const AUTH_DISCOVERY_QUERY_KEY = ['auth', 'discovery'] as const;
export const WEB_SESSION_QUERY_KEY = ['auth', 'web-session'] as const;
export const AUTH_AUTO_LOGIN_SUPPRESSION_STORAGE_KEY = 'nemo.studio.auth.explicitLogout';
export const SIGN_OUT_REQUESTED = 'sign-out-requested';
const AUTO_LOGIN_SUPPRESSED = 'true';
const AUTH_QUERY_RETRY_COUNT = 2;
const WEB_SESSION_LOGOUT_TIMEOUT_MS = 10_000;
const UNKNOWN_REFRESH_OUTCOME = 'session_refresh_outcome_unknown';
const REAUTHENTICATION_REQUIRED = 'reauthentication-required';
const AUTH_DISABLED: OidcBrowserAuthentication = { authEnabled: false };

const retryAuthDiscovery = (failureCount: number, error: Error): boolean =>
  failureCount < AUTH_QUERY_RETRY_COUNT && isRetryableOidcBrowserAuthenticationError(error);

export const readAutoLoginSuppression = () => {
  const suppression = window.sessionStorage.getItem(AUTH_AUTO_LOGIN_SUPPRESSION_STORAGE_KEY);
  return suppression === AUTO_LOGIN_SUPPRESSED || suppression === SIGN_OUT_REQUESTED
    ? suppression
    : null;
};

export const suppressAutoLogin = (): void => {
  if (readAutoLoginSuppression() === null) {
    window.sessionStorage.setItem(AUTH_AUTO_LOGIN_SUPPRESSION_STORAGE_KEY, AUTO_LOGIN_SUPPRESSED);
  }
};

export const clearAutoLoginSuppression = (): void => {
  window.sessionStorage.removeItem(AUTH_AUTO_LOGIN_SUPPRESSION_STORAGE_KEY);
};

const isStringArray = (value: unknown): value is string[] =>
  Array.isArray(value) && value.every((item) => typeof item === 'string');

const parseWebSession = (value: unknown): WebSession => {
  if (typeof value !== 'object' || value === null) {
    throw new Error('Web session response was invalid');
  }

  const session = value as Record<string, unknown>;
  if (
    typeof session.id !== 'string' ||
    typeof session.account_id !== 'string' ||
    (session.email != null && typeof session.email !== 'string') ||
    !isStringArray(session.groups) ||
    !isStringArray(session.authz_aliases)
  ) {
    throw new Error('Web session response was invalid');
  }

  return {
    id: session.id,
    email: session.email,
    groups: session.groups,
    account_id: session.account_id,
    authz_aliases: session.authz_aliases,
  };
};

const getWebSession = async (
  authentication: OidcBrowserAuthentication
): Promise<WebSession | typeof REAUTHENTICATION_REQUIRED | null> => {
  const request = await withOidcServerSessionRequest(undefined, authentication);
  const response = await fetch(`${PLATFORM_BASE_URL}/apis/auth/v2/session`, request);
  if (response.status === 401) {
    const error: unknown = await response.json().catch(() => null);
    if (
      typeof error === 'object' &&
      error !== null &&
      'code' in error &&
      error.code === UNKNOWN_REFRESH_OUTCOME
    ) {
      return REAUTHENTICATION_REQUIRED;
    }
    return null;
  }
  if (!response.ok) {
    throw new Error(`Web session lookup failed with status ${response.status}`);
  }
  return parseWebSession(await response.json());
};

const logoutWebSession = async (authentication: OidcBrowserAuthentication): Promise<void> => {
  const request = await withOidcServerSessionRequest(
    { method: 'POST', signal: AbortSignal.timeout(WEB_SESSION_LOGOUT_TIMEOUT_MS) },
    authentication
  );
  const response = await fetch(`${PLATFORM_BASE_URL}/apis/auth/v2/logout`, request);
  if (!response.ok) {
    throw new Error(`Web session logout failed with status ${response.status}`);
  }
};

// Whether this build was served with any OIDC configuration.
const isBrowserAuthConfigured = (): boolean => Boolean(AUTH_CLIENT_ID || AUTH_AUTHORITY);

const useBrowserAuthentication = () =>
  useQuery({
    queryKey: AUTH_DISCOVERY_QUERY_KEY,
    queryFn: getOidcBrowserAuthentication,
    enabled: isBrowserAuthConfigured(),
    staleTime: Infinity,
    retry: retryAuthDiscovery,
  });

export const useWebSession = (): WebSessionState => {
  const discoveryQuery = useBrowserAuthentication();
  const isAuthDisabledByBuildConfig = !isBrowserAuthConfigured();
  const authentication = isAuthDisabledByBuildConfig ? AUTH_DISABLED : discoveryQuery.data;
  const serverSessionClient = authentication?.serverSessionClient;
  const serverSessionProfile = authentication?.serverSessionProfile;
  const isServerSession = serverSessionClient !== undefined;
  const sessionQuery = useQuery({
    queryKey: [...WEB_SESSION_QUERY_KEY, serverSessionClient, serverSessionProfile],
    queryFn: () => {
      if (!authentication) {
        throw new Error('OIDC discovery was unavailable');
      }
      return getWebSession(authentication);
    },
    enabled: isServerSession,
    retry: AUTH_QUERY_RETRY_COUNT,
    staleTime: 60_000,
  });
  const sessionResult = isServerSession ? sessionQuery.data : undefined;
  const requiresSignIn = sessionResult === REAUTHENTICATION_REQUIRED;
  const session = requiresSignIn ? undefined : (sessionResult ?? undefined);

  return {
    session,
    serverSessionClient,
    serverSessionProfile,
    isServerSession,
    isAuthenticated: session !== undefined,
    requiresSignIn,
    isLoading:
      !isAuthDisabledByBuildConfig &&
      (discoveryQuery.isPending || (isServerSession && sessionQuery.isPending)),
    isError:
      !isAuthDisabledByBuildConfig &&
      (discoveryQuery.isError || (isServerSession && sessionQuery.isError)),
    authEnabled: authentication?.authEnabled ?? false,
  };
};

export const useAuthSignOut = (): (() => Promise<void>) => {
  const auth = useAuth();
  const queryClient = useQueryClient();
  const discoveryQuery = useBrowserAuthentication();
  const authentication = discoveryQuery.data;
  const toast = useToast();

  return useCallback(async () => {
    if (!authentication?.serverSessionClient) {
      await auth.signoutRedirect();
      return;
    }
    window.sessionStorage.setItem(AUTH_AUTO_LOGIN_SUPPRESSION_STORAGE_KEY, SIGN_OUT_REQUESTED);
    try {
      await logoutWebSession(authentication);
    } catch {
      toast.error('Unable to sign out. Please try again.');
      return;
    }
    window.sessionStorage.setItem(AUTH_AUTO_LOGIN_SUPPRESSION_STORAGE_KEY, AUTO_LOGIN_SUPPRESSED);
    queryClient.removeQueries({ queryKey: WEB_SESSION_QUERY_KEY });
    window.location.assign(BASE_URL || '/');
  }, [auth, authentication, queryClient, toast]);
};
