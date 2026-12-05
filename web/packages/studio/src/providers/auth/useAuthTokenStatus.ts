/*
 * SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
 * SPDX-License-Identifier: Apache-2.0
 */

import { getOidcBearerTokenStatus } from '@nemo/sdk/src/utils/oidcBearerToken';
import { useIdTokenStatus } from '@studio/providers/auth/IdTokenStatusContext';
import { useWebSession } from '@studio/providers/auth/useWebSession';
import { useMemo } from 'react';
import { useAuth } from 'react-oidc-context';

export type AuthTokenStatus = {
  /** Auth provider reports a signed-in user. */
  isAuthenticated: boolean;
  isLoading: boolean;
  /**
   * The selected bearer is past its known expiry according to the browser clock.
   */
  isExpired: boolean;
  /** The selected bearer is active or the server-side session is authenticated. */
  isTokenActive: boolean;
  /** OAuth scopes granted on the current session (from `user.scope`, space-delimited). */
  activeScopes: string[];
  /** Expiry of the selected bearer, when known. */
  expiresAt: Date | undefined;
};

/**
 * Client-side view of OIDC session: expiry and scopes from `react-oidc-context` / oidc-client-ts.
 * Does not validate the token signature; use only for UI gating. APIs must still enforce authz.
 */
export const useAuthTokenStatus = (): AuthTokenStatus => {
  const auth = useAuth();
  const webSession = useWebSession();
  const idTokenStatus = useIdTokenStatus();

  return useMemo(() => {
    if (webSession.isLoading || webSession.isError) {
      return {
        isAuthenticated: false,
        isLoading: true,
        isExpired: false,
        isTokenActive: false,
        activeScopes: [],
        expiresAt: undefined,
      };
    }

    if (webSession.isServerSession) {
      return {
        isAuthenticated: webSession.isAuthenticated,
        isLoading: false,
        isExpired: false,
        isTokenActive: webSession.isAuthenticated,
        activeScopes: [],
        expiresAt: undefined,
      };
    }

    const user = auth.user;
    const isAuthenticated = idTokenStatus?.isActive ?? (auth.isAuthenticated && user != null);
    const accessTokenStatus = getOidcBearerTokenStatus(user);
    const expiresAtMs = idTokenStatus ? idTokenStatus.expiresAtMs : accessTokenStatus.expiresAtMs;
    const isExpired = idTokenStatus?.isExpired ?? (isAuthenticated && accessTokenStatus.isExpired);
    const isTokenActive =
      idTokenStatus?.isActive ?? (isAuthenticated && Boolean(accessTokenStatus.token));

    const scopeString = user?.scope?.trim() ?? '';
    const activeScopes = scopeString
      ? scopeString.split(/\s+/).filter((s): s is string => Boolean(s))
      : [];

    return {
      isAuthenticated,
      isLoading: auth.isLoading,
      isExpired,
      isTokenActive,
      activeScopes,
      expiresAt: expiresAtMs != null ? new Date(expiresAtMs) : undefined,
    };
  }, [
    auth.isAuthenticated,
    auth.isLoading,
    auth.user,
    idTokenStatus,
    webSession.isAuthenticated,
    webSession.isError,
    webSession.isLoading,
    webSession.isServerSession,
  ]);
};
