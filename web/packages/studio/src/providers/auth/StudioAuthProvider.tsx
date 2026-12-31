// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { BASE_URL } from '@studio/constants/environment';
import { ROUTES } from '@studio/constants/routes';
import { IdTokenLifecycleProvider } from '@studio/providers/auth/IdTokenLifecycleProvider';
import { OidcBearerTokenSourceContext } from '@studio/providers/auth/useOidcBearerToken';
import { useBrowserAuthentication } from '@studio/providers/auth/useWebSession';
import { WebStorageStateStore } from 'oidc-client-ts';
import type { ReactNode } from 'react';
import { AuthProvider } from 'react-oidc-context';

/**
 * Expand OAuth scopes by prepending scope_prefix to custom scopes.
 *
 * Standard OIDC scopes (openid, profile, email, offline_access) are kept as-is.
 * Custom scopes containing ':' or ending with '.default' get the prefix prepended.
 * This matches the logic in the CLI (sdk/.../cli/commands/auth.py).
 */
const expandScopes = (scopes: string, scopePrefix?: string): string => {
  if (!scopePrefix) {
    return scopes;
  }
  const prefix = scopePrefix.endsWith('/') ? scopePrefix : `${scopePrefix}/`;

  return scopes
    .split(/\s+/)
    .filter(Boolean)
    .map((s) => (s.includes(':') || s.endsWith('.default') ? `${prefix}${s}` : s))
    .join(' ');
};

const redirectUri = [
  window.location.origin,
  ...BASE_URL.split('/'),
  ...ROUTES.auth.success.split('/'),
]
  .filter(Boolean)
  .join('/');

const userStore = new WebStorageStateStore({ store: window.localStorage });

interface StudioAuthProviderProps {
  children: ReactNode;
}

export const StudioAuthProvider = ({ children }: StudioAuthProviderProps) => {
  const { data: authentication } = useBrowserAuthentication();
  const profile = authentication?.directProfile;
  const source = profile?.bearerTokenSource;
  const metadataSeed = {
    ...(profile?.authorizationEndpoint
      ? { authorization_endpoint: profile.authorizationEndpoint }
      : {}),
    ...(profile?.tokenEndpoint ? { token_endpoint: profile.tokenEndpoint } : {}),
  };

  return (
    <AuthProvider
      key={profile ? JSON.stringify([profile.issuer, profile.clientId]) : 'inactive'}
      client_id={profile?.clientId ?? ''}
      redirect_uri={redirectUri}
      authority={profile?.issuer ?? ''}
      scope={expandScopes(profile?.scopes || 'openid profile email', profile?.scopePrefix)}
      metadataSeed={metadataSeed}
      userStore={userStore}
      loadUserInfo={false}
      skipSigninCallback={!profile}
      automaticSilentRenew={source === 'access_token'}
    >
      <OidcBearerTokenSourceContext.Provider value={source}>
        {source === 'id_token' ? (
          <IdTokenLifecycleProvider>{children}</IdTokenLifecycleProvider>
        ) : (
          children
        )}
      </OidcBearerTokenSourceContext.Provider>
    </AuthProvider>
  );
};
