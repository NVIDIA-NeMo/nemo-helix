// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getOidcBearerTokenStatus } from '@nemo/sdk/src/utils/oidcBearerToken';
import { IdTokenStatusContext } from '@studio/providers/auth/IdTokenStatusContext';
import { useWebSession } from '@studio/providers/auth/useWebSession';
import { ErrorResponse, ErrorTimeout } from 'oidc-client-ts';
import { type ReactNode, useEffect, useMemo, useReducer, useRef } from 'react';
import { type AuthState, hasAuthParams, useAuth } from 'react-oidc-context';

const RENEWAL_LEAD_MS = 60_000;
const RENEWAL_RETRY_DELAY_MS = 5_000;
const MAX_TIMEOUT_MS = 2_147_483_647;

interface RenewalAttempt {
  expiresAtMs: number;
  errorAtStart: AuthState['error'];
  retried: boolean;
}

export const IdTokenLifecycleProvider = ({ children }: { children: ReactNode }) => {
  const { user, signinSilent, isLoading, activeNavigator, error } = useAuth();
  const webSession = useWebSession();
  const enabled = !webSession.isLoading && !webSession.isError && !webSession.isServerSession;
  const { token, expiresAtMs, isExpired } = getOidcBearerTokenStatus(
    enabled ? user : undefined,
    'id_token'
  );
  const isActive = Boolean(token);
  const canRenew = !isLoading && !activeNavigator && !hasAuthParams();
  const attempt = useRef<RenewalAttempt | undefined>(undefined);
  const usesRefreshToken = Boolean(user?.refresh_token);
  const [, notifyExpiry] = useReducer((version: number) => version + 1, 0);

  useEffect(() => {
    if (expiresAtMs === undefined || !isActive) {
      return;
    }

    const now = Date.now();
    const renewAt = expiresAtMs - Math.min(RENEWAL_LEAD_MS, (expiresAtMs - now) / 2);
    const lastAttempt = attempt.current?.expiresAtMs === expiresAtMs ? attempt.current : undefined;
    const cause = error?.innerError;
    // A refresh-token timeout can mean the IdP already rotated the token.
    const retryable =
      error?.source === 'signinSilent' &&
      ((cause instanceof ErrorResponse && cause.error === 'temporarily_unavailable') ||
        (!usesRefreshToken && (cause instanceof ErrorTimeout || cause instanceof TypeError)));
    const isRetry = Boolean(
      lastAttempt && !lastAttempt.retried && error !== lastAttempt.errorAtStart && retryable
    );
    let nextAttemptAt = lastAttempt
      ? isRetry
        ? now + RENEWAL_RETRY_DELAY_MS
        : expiresAtMs
      : renewAt;
    let timer: number;

    const checkExpiry = () => {
      window.clearTimeout(timer);
      const now = Date.now();
      if (now >= expiresAtMs) {
        notifyExpiry();
        return;
      }

      const canSend = canRenew && window.navigator.onLine;
      if (canSend && now >= nextAttemptAt && nextAttemptAt < expiresAtMs) {
        attempt.current = { expiresAtMs, errorAtStart: error, retried: isRetry };
        nextAttemptAt = expiresAtMs;
        void signinSilent().catch(() => undefined);
      }

      const deadline = canSend ? Math.min(nextAttemptAt, expiresAtMs) : expiresAtMs;
      timer = window.setTimeout(checkExpiry, Math.min(MAX_TIMEOUT_MS, Math.ceil(deadline - now)));
    };

    checkExpiry();
    document.addEventListener('visibilitychange', checkExpiry);
    window.addEventListener('online', checkExpiry);
    return () => {
      window.clearTimeout(timer);
      document.removeEventListener('visibilitychange', checkExpiry);
      window.removeEventListener('online', checkExpiry);
    };
  }, [canRenew, error, expiresAtMs, isActive, signinSilent, usesRefreshToken]);

  const status = useMemo(
    () => (enabled ? { expiresAtMs, isActive, isExpired } : undefined),
    [enabled, expiresAtMs, isActive, isExpired]
  );

  return <IdTokenStatusContext.Provider value={status}>{children}</IdTokenStatusContext.Provider>;
};
