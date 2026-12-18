// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { OidcServerSessionProfile } from '@nemo/sdk/src/utils/oidcBrowserAuthentication';
import { trimTrailingSlashes } from '@nemo/sdk/src/utils/url';
import {
  AUTH_AUTHORITY,
  AUTH_CLIENT_ID,
  BASE_URL,
  PLATFORM_BASE_URL,
} from '@studio/constants/environment';
import { useIdTokenStatus } from '@studio/providers/auth/IdTokenStatusContext';
import {
  clearAutoLoginSuppression,
  readAutoLoginSuppression,
  SIGN_OUT_REQUESTED,
  suppressAutoLogin,
  useWebSession,
} from '@studio/providers/auth/useWebSession';
import { useCallback, useEffect, useState } from 'react';
import { hasAuthParams, useAuth } from 'react-oidc-context';
import { useLocation } from 'react-router';

/**
 * This hook is used to automatically handle the login process.
 *
 * Mirrors logic in useAutoSignin that can be enabled when the AUTH_CLIENT_ID and AUTH_AUTHORITY env vars are set.
 *
 * @returns auth state for blocking pending auth, visible auth errors, explicit sign-out, and manual sign-in
 */
export interface AuthAutoLoginState {
  canSignIn: boolean;
  canSignOut: boolean;
  isAuthError: boolean;
  isAuthPending: boolean;
  isSignedOut: boolean;
  signIn: () => void;
}

export const AUTH_SERVER_SESSION_LOGIN_ATTEMPT_STORAGE_KEY =
  'nemo.studio.auth.serverSessionLoginAttempt';
const SERVER_SESSION_LOGIN_RETRY_SUPPRESSION_MS = 60_000;

const getServerSessionReturnTo = (pathname: string, search: string, hash: string): string => {
  const studioBasePath = trimTrailingSlashes(BASE_URL);
  return `${studioBasePath}${pathname}${search}${hash}`;
};

const getServerSessionLoginUrl = (
  serverSessionClient: string,
  pathname: string,
  search: string,
  hash: string,
  profile?: OidcServerSessionProfile
): string => {
  const params = new URLSearchParams(
    profile
      ? { client_id: profile.clientId, issuer: profile.issuer }
      : { client: serverSessionClient }
  );
  params.set('return_to', getServerSessionReturnTo(pathname, search, hash));
  return `${PLATFORM_BASE_URL}/apis/auth/v2/login?${params.toString()}`;
};

const clearServerSessionLoginAttempt = (): void => {
  window.sessionStorage.removeItem(AUTH_SERVER_SESSION_LOGIN_ATTEMPT_STORAGE_KEY);
};

const markServerSessionLoginAttempt = (): void => {
  window.sessionStorage.setItem(AUTH_SERVER_SESSION_LOGIN_ATTEMPT_STORAGE_KEY, String(Date.now()));
};

const hasRecentServerSessionLoginAttempt = (): boolean => {
  const attemptedAt = Number(
    window.sessionStorage.getItem(AUTH_SERVER_SESSION_LOGIN_ATTEMPT_STORAGE_KEY)
  );
  if (!Number.isFinite(attemptedAt) || attemptedAt <= 0) {
    clearServerSessionLoginAttempt();
    return false;
  }
  if (Date.now() - attemptedAt > SERVER_SESSION_LOGIN_RETRY_SUPPRESSION_MS) {
    clearServerSessionLoginAttempt();
    return false;
  }
  return true;
};

export const useAuthAutoLogin = (): AuthAutoLoginState => {
  const auth = useAuth();
  const [hasAttemptedLogin, setHasAttemptedLogin] = useState(false);
  const [hasRecentServerSessionLoginAttemptState, setHasRecentServerSessionLoginAttemptState] =
    useState(hasRecentServerSessionLoginAttempt);
  const autoLoginSuppression = readAutoLoginSuppression();
  const location = useLocation();
  const webSession = useWebSession();
  const idTokenStatus = useIdTokenStatus();
  const hasOidcAuthParams = hasAuthParams();
  const isE2E = typeof window !== 'undefined' && window.localStorage.getItem('e2e_test') === 'true';
  const isDirectPublicAuthEnabled = Boolean(AUTH_CLIENT_ID && AUTH_AUTHORITY);
  const isAuthEnabled = webSession.isServerSession
    ? webSession.authEnabled
    : isDirectPublicAuthEnabled;
  const isAuthenticated = webSession.isServerSession
    ? webSession.isAuthenticated
    : (idTokenStatus?.isActive ?? auth.isAuthenticated);
  const isAuthenticationLoading =
    webSession.isLoading || (!webSession.isServerSession && auth.isLoading);
  const shouldSuppressServerSessionLogin =
    webSession.isServerSession &&
    !hasOidcAuthParams &&
    (webSession.requiresSignIn ||
      (autoLoginSuppression !== null &&
        !isAuthenticated &&
        !isAuthenticationLoading &&
        !webSession.isError));
  const requiresIdTokenSignIn =
    isDirectPublicAuthEnabled &&
    idTokenStatus?.isActive === false &&
    auth.user != null &&
    !hasOidcAuthParams &&
    !isAuthenticationLoading &&
    !auth.activeNavigator &&
    !isE2E;
  const isSignedOut = shouldSuppressServerSessionLogin || requiresIdTokenSignIn;
  const shouldBlockServerSessionLoginRetry =
    webSession.isServerSession &&
    hasRecentServerSessionLoginAttemptState &&
    !isAuthenticated &&
    !isAuthenticationLoading &&
    !webSession.isError;
  const shouldAttemptLogin =
    isAuthEnabled &&
    !isSignedOut &&
    !shouldBlockServerSessionLoginRetry &&
    !hasAttemptedLogin &&
    !hasOidcAuthParams &&
    !isAuthenticated &&
    !auth?.activeNavigator &&
    !isAuthenticationLoading &&
    !webSession.isError &&
    !isE2E;

  const redirectToServerSessionLogin = useCallback(
    (serverSessionClient: string) => {
      markServerSessionLoginAttempt();
      setHasRecentServerSessionLoginAttemptState(true);
      setHasAttemptedLogin(true);
      window.location.assign(
        getServerSessionLoginUrl(
          serverSessionClient,
          location.pathname,
          location.search,
          location.hash,
          webSession.serverSessionProfile
        )
      );
    },
    [location.hash, location.pathname, location.search, webSession.serverSessionProfile]
  );

  const signIn = useCallback(() => {
    clearAutoLoginSuppression();

    if (webSession.serverSessionClient) {
      redirectToServerSessionLogin(webSession.serverSessionClient);
      return;
    }

    setHasAttemptedLogin(true);
    void auth.signinRedirect({
      state: {
        path: location.pathname,
        search: location.search,
      },
    });
  }, [
    auth,
    location.pathname,
    location.search,
    redirectToServerSessionLogin,
    webSession.serverSessionClient,
  ]);

  useEffect(() => {
    if (webSession.serverSessionClient && shouldAttemptLogin) {
      redirectToServerSessionLogin(webSession.serverSessionClient);
      return;
    }
    if (shouldAttemptLogin) {
      auth.signinRedirect({
        state: {
          path: location.pathname,
          search: location.search,
        },
      });
      setHasAttemptedLogin(true);
    }
  }, [
    auth,
    location.pathname,
    location.search,
    redirectToServerSessionLogin,
    shouldAttemptLogin,
    webSession.serverSessionClient,
  ]);

  useEffect(() => {
    if (
      hasRecentServerSessionLoginAttemptState &&
      (hasOidcAuthParams ||
        isAuthenticated ||
        (!webSession.isLoading && !webSession.isServerSession))
    ) {
      clearServerSessionLoginAttempt();
      setHasRecentServerSessionLoginAttemptState(false);
    }
  }, [
    hasOidcAuthParams,
    hasRecentServerSessionLoginAttemptState,
    isAuthenticated,
    webSession.isLoading,
    webSession.isServerSession,
  ]);

  useEffect(() => {
    if (webSession.requiresSignIn) {
      suppressAutoLogin();
    }
  }, [webSession.requiresSignIn]);

  useEffect(() => {
    if (
      autoLoginSuppression !== null &&
      (hasOidcAuthParams ||
        (isAuthenticated && autoLoginSuppression !== SIGN_OUT_REQUESTED) ||
        (!webSession.isLoading && !webSession.isServerSession))
    ) {
      clearAutoLoginSuppression();
    }
  }, [
    hasOidcAuthParams,
    isAuthenticated,
    autoLoginSuppression,
    webSession.isLoading,
    webSession.isServerSession,
  ]);

  const shouldBlockForAuth = !isE2E && !hasOidcAuthParams && !isSignedOut;
  const isAuthError =
    shouldBlockForAuth && (webSession.isError || shouldBlockServerSessionLoginRetry);

  // Hide the UI when auth is enabled but the user is not authenticated and we're not handling a callback
  const isAuthPending =
    shouldBlockForAuth &&
    !isAuthError &&
    (webSession.isLoading || (isAuthEnabled && !isAuthenticated));

  return {
    canSignIn: isAuthEnabled,
    canSignOut: webSession.isServerSession,
    isAuthError,
    isAuthPending,
    isSignedOut,
    signIn,
  };
};
