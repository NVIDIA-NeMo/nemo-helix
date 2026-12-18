// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { OidcBrowserAuthentication } from '@nemo/sdk/src/utils/oidcBrowserAuthentication';
import { StudioAuthProvider } from '@studio/providers/auth/StudioAuthProvider';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, waitFor } from '@testing-library/react';
import type { AuthProviderProps } from 'react-oidc-context';

const mocks = vi.hoisted(() => ({
  discover: vi.fn<() => Promise<OidcBrowserAuthentication>>(),
  mountAuthProvider: vi.fn<(props: AuthProviderProps) => void>(),
}));

vi.mock('@nemo/sdk/src/utils/oidcBrowserAuthentication', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@nemo/sdk/src/utils/oidcBrowserAuthentication')>()),
  getOidcBrowserAuthentication: mocks.discover,
}));

vi.mock('react-oidc-context', () => ({
  AuthProvider: (props: AuthProviderProps) => {
    mocks.mountAuthProvider(props);
    return props.children;
  },
  hasAuthParams: () => false,
  useAuth: () => ({ isLoading: true }),
}));

const renderProvider = () =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <StudioAuthProvider>Studio</StudioAuthProvider>
    </QueryClientProvider>
  );

beforeEach(() => {
  mocks.discover.mockReset();
  mocks.mountAuthProvider.mockClear();
});

const deferDiscovery = () => {
  let finishDiscovery: (authentication: OidcBrowserAuthentication) => void = () => {};
  mocks.discover.mockReturnValue(
    new Promise((resolve) => {
      finishDiscovery = resolve;
    })
  );
  return finishDiscovery;
};

it('waits for discovery before enabling direct sign-in and processing its callback', async () => {
  const finishDiscovery = deferDiscovery();
  renderProvider();

  expect(mocks.mountAuthProvider).toHaveBeenLastCalledWith(
    expect.objectContaining({ skipSigninCallback: true, automaticSilentRenew: false })
  );
  finishDiscovery({
    authEnabled: true,
    directProfile: {
      issuer: 'https://alternate.example.test',
      clientId: 'standalone-studio',
      scopes: 'openid platform:read',
      scopePrefix: 'api://helix',
      bearerTokenSource: 'id_token',
      authorizationEndpoint: 'https://alternate.example.test/authorize',
      tokenEndpoint: 'https://alternate.example.test/token',
    },
  });

  await waitFor(() =>
    expect(mocks.mountAuthProvider).toHaveBeenLastCalledWith(
      expect.objectContaining({
        authority: 'https://alternate.example.test',
        client_id: 'standalone-studio',
        scope: 'openid api://helix/platform:read',
        skipSigninCallback: false,
        automaticSilentRenew: false,
        metadataSeed: {
          authorization_endpoint: 'https://alternate.example.test/authorize',
          token_endpoint: 'https://alternate.example.test/token',
        },
      })
    )
  );
  expect(mocks.discover).toHaveBeenCalledOnce();
});

it.each([
  { authEnabled: false },
  { authEnabled: true, serverSessionClient: 'confidential' },
] as const)(
  'keeps direct callback processing disabled without a direct profile',
  async (authentication) => {
    const finishDiscovery = deferDiscovery();
    renderProvider();
    const pendingRenderCount = mocks.mountAuthProvider.mock.calls.length;

    finishDiscovery(authentication);

    await waitFor(() =>
      expect(mocks.mountAuthProvider.mock.calls.length).toBeGreaterThan(pendingRenderCount)
    );
    expect(mocks.mountAuthProvider).toHaveBeenLastCalledWith(
      expect.objectContaining({
        client_id: '',
        skipSigninCallback: true,
        automaticSilentRenew: false,
      })
    );
  }
);
