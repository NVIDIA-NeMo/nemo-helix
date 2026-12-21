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
const CALLBACK_RECHECK_DELAY_MS = 1_000;
// Browser timers take a signed 32-bit delay in milliseconds.
const MAX_BROWSER_TIMEOUT_MS = 2 ** 31 - 1;

interface RenewalAttempt {
  token: string;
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
  const canRenew = !isLoading && !activeNavigator;
  const attempt = useRef<RenewalAttempt | undefined>(undefined);
  const usesRefreshToken = Boolean(user?.refresh_token);
  const [, notifyExpiry] = useReducer((version: number) => version + 1, 0);

  useEffect(() => {
    if (expiresAtMs === undefined || !token) {
      return;
    }

    const now = Date.now();
    const renewAt = expiresAtMs - Math.min(RENEWAL_LEAD_MS, (expiresAtMs - now) / 2);
    const lastAttempt = attempt.current?.token === token ? attempt.current : undefined;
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
        if (hasAuthParams()) {
          // Studio can leave the sign-in callback without re-rendering this provider.
          nextAttemptAt = Math.min(now + CALLBACK_RECHECK_DELAY_MS, expiresAtMs);
        } else {
          attempt.current = { token, errorAtStart: error, retried: isRetry };
          nextAttemptAt = expiresAtMs;
          void signinSilent().catch(() => undefined);
        }
      }

      const deadline =
        canSend && nextAttemptAt > now ? Math.min(nextAttemptAt, expiresAtMs) : expiresAtMs;
      timer = window.setTimeout(
        checkExpiry,
        Math.min(MAX_BROWSER_TIMEOUT_MS, Math.ceil(deadline - now))
      );
    };

    checkExpiry();
    document.addEventListener('visibilitychange', checkExpiry);
    window.addEventListener('online', checkExpiry);
    return () => {
      window.clearTimeout(timer);
      document.removeEventListener('visibilitychange', checkExpiry);
      window.removeEventListener('online', checkExpiry);
    };
  }, [canRenew, error, expiresAtMs, signinSilent, token, usesRefreshToken]);

  const status = useMemo(
    () => (enabled ? { expiresAtMs, isActive, isExpired } : undefined),
    [enabled, expiresAtMs, isActive, isExpired]
  );

  return <IdTokenStatusContext.Provider value={status}>{children}</IdTokenStatusContext.Provider>;
};
