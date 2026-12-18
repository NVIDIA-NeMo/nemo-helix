// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { server } from '@studio/mocks/node';
import { IdTokenLifecycleProvider } from '@studio/providers/auth/IdTokenLifecycleProvider';
import {
  AUTH_SERVER_SESSION_LOGIN_ATTEMPT_STORAGE_KEY,
  useAuthAutoLogin,
} from '@studio/providers/auth/useAuthLogin';
import { useAuthProfile } from '@studio/providers/auth/useAuthProfile';
import { useAuthTokenStatus } from '@studio/providers/auth/useAuthTokenStatus';
import {
  AUTH_DISCOVERY_QUERY_KEY,
  SIGN_OUT_REQUESTED,
  AUTH_AUTO_LOGIN_SUPPRESSION_STORAGE_KEY,
  useAuthSignOut,
  useWebSession,
  WEB_SESSION_QUERY_KEY,
} from '@studio/providers/auth/useWebSession';
import {
  mockAuthState,
  mockSigninRedirect,
  mockSignoutRedirect,
} from '@studio/tests/mocks/react-oidc-context';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, renderHook, waitFor } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { ErrorResponse, ErrorTimeout } from 'oidc-client-ts';
import type { ReactNode } from 'react';
import { hasAuthParams } from 'react-oidc-context';
import { MemoryRouter } from 'react-router';

const mocks = vi.hoisted(() => ({
  authAuthority: 'https://idp.example.com' as string | undefined,
  authClientId: 'nemo-helix-user' as string | undefined,
  isRetryableDiscoveryError: vi.fn(),
  removeQueries: vi.fn(),
  toastError: vi.fn(),
  useQuery: vi.fn(),
  withOidcServerSessionRequest: vi.fn(),
}));

vi.mock('@nemo/common/src/providers/toast/useToast', () => ({
  useToast: () => ({
    error: mocks.toastError,
  }),
}));

vi.mock('@studio/constants/environment', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@studio/constants/environment')>()),
  get AUTH_AUTHORITY() {
    return mocks.authAuthority;
  },
  get AUTH_CLIENT_ID() {
    return mocks.authClientId;
  },
  BASE_URL: '/studio/',
}));

vi.mock('@nemo/sdk/src/utils/oidcBrowserAuthentication', () => ({
  getOidcBrowserAuthentication: vi.fn(),
  isRetryableOidcBrowserAuthenticationError: mocks.isRetryableDiscoveryError,
  withOidcServerSessionRequest: mocks.withOidcServerSessionRequest,
}));

vi.mock('@tanstack/react-query', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@tanstack/react-query')>()),
  useQuery: mocks.useQuery,
  useQueryClient: () => ({ removeQueries: mocks.removeQueries }),
}));

const session = {
  id: 'user-1',
  email: 'user@example.com',
  groups: ['nemo-users'],
  account_id: 'account-1',
  authz_aliases: ['user-1', 'user@example.com'],
};

const confidentialAuthentication = {
  authEnabled: true,
  serverSessionClient: 'confidential',
} as const;

const publicSessionAuthentication = {
  authEnabled: true,
  serverSessionClient: 'public',
} as const;

let discoveryResult: Record<string, unknown>;
let sessionResult: Record<string, unknown>;

const wrapper = ({ children }: { children: ReactNode }) => (
  <MemoryRouter initialEntries={['/workspaces/example?tab=models#details']}>
    {children}
  </MemoryRouter>
);

describe('server-side browser sessions', () => {
  beforeEach(() => {
    mocks.authAuthority = 'https://idp.example.com';
    mocks.authClientId = 'nemo-helix-user';
    mocks.isRetryableDiscoveryError.mockReset();
    mocks.isRetryableDiscoveryError.mockImplementation(
      (error: unknown) => error instanceof TypeError
    );
    discoveryResult = {
      data: confidentialAuthentication,
      isPending: false,
      isError: false,
    };
    sessionResult = { data: session, isPending: false, isError: false };
    mocks.useQuery.mockReset();
    mocks.useQuery.mockImplementation(({ queryKey }: { queryKey: readonly string[] }) =>
      queryKey[1] === 'discovery' ? discoveryResult : sessionResult
    );
    mocks.removeQueries.mockReset();
    mocks.toastError.mockReset();
    mocks.withOidcServerSessionRequest.mockReset();
    mocks.withOidcServerSessionRequest.mockImplementation(async (init?: RequestInit) => {
      const headers = new Headers(init?.headers);
      headers.set('X-Source', 'NeMo Studio');
      return { ...init, credentials: 'include', headers };
    });
    window.sessionStorage.removeItem(AUTH_AUTO_LOGIN_SUPPRESSION_STORAGE_KEY);
    window.sessionStorage.removeItem(AUTH_SERVER_SESSION_LOGIN_ATTEMPT_STORAGE_KEY);
    mockAuthState.isAuthenticated = true;
    mockSigninRedirect.mockReset();
    mockSignoutRedirect.mockReset();
    vi.mocked(window.location.assign).mockReset();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('uses the confidential session for profile and authentication state', () => {
    const webSession = renderHook(() => useWebSession()).result;
    const profile = renderHook(() => useAuthProfile()).result;
    const tokenStatus = renderHook(() => useAuthTokenStatus()).result;

    expect(webSession.current).toMatchObject({
      serverSessionClient: 'confidential',
      isAuthenticated: true,
      isLoading: false,
      isError: false,
    });
    expect(profile.current).toEqual({
      id: 'user-1',
      name: 'user@example.com',
      email: 'user@example.com',
      workspace: 'user',
    });
    expect(tokenStatus.current).toMatchObject({
      isAuthenticated: true,
      isTokenActive: true,
      isLoading: false,
      activeScopes: [],
    });
  });

  it.each([
    ['confidential', confidentialAuthentication],
    ['public', publicSessionAuthentication],
  ] as const)('redirects an unauthenticated %s session through the broker', async (_, auth) => {
    discoveryResult = { data: auth, isPending: false, isError: false };
    sessionResult = { data: undefined, isPending: false, isError: false };

    renderHook(() => useAuthAutoLogin(), { wrapper });

    await waitFor(() =>
      expect(window.location.assign).toHaveBeenCalledWith(
        `http://localhost:8080/apis/auth/v2/login?client=${auth.serverSessionClient}&return_to=%2Fstudio%2Fworkspaces%2Fexample%3Ftab%3Dmodels%23details`
      )
    );
    expect(
      Number(window.sessionStorage.getItem(AUTH_SERVER_SESSION_LOGIN_ATTEMPT_STORAGE_KEY))
    ).toBeGreaterThan(0);
  });

  it('passes the discovered issuer and client ID to the broker', async () => {
    discoveryResult = {
      data: {
        ...confidentialAuthentication,
        serverSessionProfile: {
          issuer: 'https://idp.example.com/alternate',
          clientId: 'studio+web',
        },
      },
      isPending: false,
      isError: false,
    };
    sessionResult = { data: undefined, isPending: false, isError: false };

    renderHook(() => useAuthAutoLogin(), { wrapper });

    await waitFor(() =>
      expect(window.location.assign).toHaveBeenCalledWith(
        'http://localhost:8080/apis/auth/v2/login?client_id=studio%2Bweb&issuer=https%3A%2F%2Fidp.example.com%2Falternate&return_to=%2Fstudio%2Fworkspaces%2Fexample%3Ftab%3Dmodels%23details'
      )
    );
  });

  it('shows an auth error instead of repeating a recent server-session login redirect', () => {
    sessionResult = { data: undefined, isPending: false, isError: false };
    window.sessionStorage.setItem(
      AUTH_SERVER_SESSION_LOGIN_ATTEMPT_STORAGE_KEY,
      String(Date.now())
    );

    const login = renderHook(() => useAuthAutoLogin(), { wrapper }).result;

    expect(login.current.isAuthError).toBe(true);
    expect(login.current.isAuthPending).toBe(false);
    expect(window.location.assign).not.toHaveBeenCalled();
  });

  it('retries server-session login after the stored redirect guard expires', async () => {
    sessionResult = { data: undefined, isPending: false, isError: false };
    window.sessionStorage.setItem(
      AUTH_SERVER_SESSION_LOGIN_ATTEMPT_STORAGE_KEY,
      String(Date.now() - 120_000)
    );

    renderHook(() => useAuthAutoLogin(), { wrapper });

    await waitFor(() =>
      expect(window.location.assign).toHaveBeenCalledWith(
        'http://localhost:8080/apis/auth/v2/login?client=confidential&return_to=%2Fstudio%2Fworkspaces%2Fexample%3Ftab%3Dmodels%23details'
      )
    );
  });

  it('offers sign-in after an explicit server-session logout', () => {
    discoveryResult = { data: confidentialAuthentication, isPending: false, isError: false };
    sessionResult = { data: undefined, isPending: false, isError: false };
    window.sessionStorage.setItem(AUTH_AUTO_LOGIN_SUPPRESSION_STORAGE_KEY, 'true');

    const login = renderHook(() => useAuthAutoLogin(), { wrapper }).result;

    expect(login.current.isAuthError).toBe(false);
    expect(login.current.isAuthPending).toBe(false);
    expect(login.current.isSignedOut).toBe(true);
    expect(window.location.assign).not.toHaveBeenCalled();

    act(() => login.current.signIn());

    expect(window.sessionStorage.getItem(AUTH_AUTO_LOGIN_SUPPRESSION_STORAGE_KEY)).toBeNull();
    expect(window.location.assign).toHaveBeenCalledWith(
      'http://localhost:8080/apis/auth/v2/login?client=confidential&return_to=%2Fstudio%2Fworkspaces%2Fexample%3Ftab%3Dmodels%23details'
    );
  });

  it('clears explicit logout suppression once a server session exists again', async () => {
    window.sessionStorage.setItem(AUTH_AUTO_LOGIN_SUPPRESSION_STORAGE_KEY, 'true');

    renderHook(() => useAuthAutoLogin(), { wrapper });

    await waitFor(() =>
      expect(window.sessionStorage.getItem(AUTH_AUTO_LOGIN_SUPPRESSION_STORAGE_KEY)).toBeNull()
    );
  });

  it('clears the server-session redirect guard once a server session exists', async () => {
    window.sessionStorage.setItem(
      AUTH_SERVER_SESSION_LOGIN_ATTEMPT_STORAGE_KEY,
      String(Date.now())
    );

    renderHook(() => useAuthAutoLogin(), { wrapper });

    await waitFor(() =>
      expect(
        window.sessionStorage.getItem(AUTH_SERVER_SESSION_LOGIN_ATTEMPT_STORAGE_KEY)
      ).toBeNull()
    );
  });

  it.each([
    null,
    '{"detail":"Missing session"}',
    '{"detail":"Sign-in refresh outcome is unknown; sign in again"}',
    '{"detail":"Sign-in refresh outcome is unknown; sign in again","code":"other_error"}',
  ])('represents an ordinary 401 with body %j as empty query data', async (body) => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(body, { status: 401 }));
    vi.stubGlobal('fetch', fetchMock);
    renderHook(() => useWebSession());

    const sessionQuery = mocks.useQuery.mock.calls.find(
      ([options]) => options.queryKey[1] === 'web-session'
    )?.[0] as { queryFn: () => Promise<unknown> } | undefined;

    await expect(sessionQuery?.queryFn()).resolves.toBeNull();
  });

  describe('server session refresh recovery', () => {
    const sessionKey = [...WEB_SESSION_QUERY_KEY, 'confidential'];
    let queryClient: QueryClient;

    const queryWrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={['/workspaces/example?tab=models#details']}>
          {children}
        </MemoryRouter>
      </QueryClientProvider>
    );

    beforeEach(async () => {
      const { useQuery } =
        await vi.importActual<typeof import('@tanstack/react-query')>('@tanstack/react-query');
      mocks.useQuery.mockImplementation(useQuery);
      queryClient = new QueryClient({ defaultOptions: { queries: { retryDelay: 0 } } });
      queryClient.setQueryData(AUTH_DISCOVERY_QUERY_KEY, confidentialAuthentication);
    });

    it.each([
      {
        scenario: 'initial lookup',
        hasCachedSession: false,
        detail: 'Sign-in refresh outcome is unknown; sign in again',
      },
      {
        scenario: 'background lookup with revised wording',
        hasCachedSession: true,
        detail: 'The identity provider could not renew this session. Please sign in again.',
      },
    ])(
      'offers manual sign-in without logging out after an unknown refresh outcome on $scenario',
      async ({ hasCachedSession, detail }) => {
        if (hasCachedSession) {
          queryClient.setQueryData(sessionKey, session, { updatedAt: 1 });
        }
        const logout = vi.fn();
        server.use(
          http.get('http://localhost:8080/apis/auth/v2/session', () =>
            HttpResponse.json({ detail, code: 'session_refresh_outcome_unknown' }, { status: 401 })
          ),
          http.post('http://localhost:8080/apis/auth/v2/logout', () => {
            logout();
            return new HttpResponse(null, { status: 204 });
          })
        );

        const { result } = renderHook(() => useAuthAutoLogin(), { wrapper: queryWrapper });

        await waitFor(() => expect(result.current.isSignedOut).toBe(true));
        expect(logout).not.toHaveBeenCalled();
        expect(result.current.isAuthError).toBe(false);
        expect(result.current.isAuthPending).toBe(false);
        expect(window.sessionStorage.getItem(AUTH_AUTO_LOGIN_SUPPRESSION_STORAGE_KEY)).toBe('true');
        expect(window.location.assign).not.toHaveBeenCalled();

        act(() => result.current.signIn());

        expect(window.sessionStorage.getItem(AUTH_AUTO_LOGIN_SUPPRESSION_STORAGE_KEY)).toBeNull();
        expect(window.location.assign).toHaveBeenCalledExactlyOnceWith(
          'http://localhost:8080/apis/auth/v2/login?client=confidential&return_to=%2Fstudio%2Fworkspaces%2Fexample%3Ftab%3Dmodels%23details'
        );
      }
    );

    it('starts fresh sign-in after the session lookup runs out of retries', async () => {
      const getSession = vi.fn(() =>
        HttpResponse.json({ detail: 'Refresh already in progress' }, { status: 409 })
      );
      server.use(http.get('http://localhost:8080/apis/auth/v2/session', getSession));

      const { result } = renderHook(() => useAuthAutoLogin(), { wrapper: queryWrapper });

      await waitFor(() =>
        expect(result.current).toMatchObject({
          canSignIn: true,
          canSignOut: true,
          isAuthError: true,
          isAuthPending: false,
          isSignedOut: false,
        })
      );
      expect(getSession).toHaveBeenCalledTimes(3);
      expect(window.location.assign).not.toHaveBeenCalled();

      act(() => result.current.signIn());

      expect(window.location.assign).toHaveBeenCalledExactlyOnceWith(
        'http://localhost:8080/apis/auth/v2/login?client=confidential&return_to=%2Fstudio%2Fworkspaces%2Fexample%3Ftab%3Dmodels%23details'
      );
    });

    it('reuses a successful session after a transient refresh conflict', async () => {
      const getSession = vi
        .fn()
        .mockReturnValueOnce(
          HttpResponse.json({ detail: 'Refresh already in progress' }, { status: 409 })
        )
        .mockReturnValueOnce(HttpResponse.json({ ...session, id: 'renewed-user' }));
      const logout = vi.fn();
      server.use(
        http.get('http://localhost:8080/apis/auth/v2/session', getSession),
        http.post('http://localhost:8080/apis/auth/v2/logout', () => {
          logout();
          return new HttpResponse(null, { status: 204 });
        })
      );

      const { result } = renderHook(() => useWebSession(), { wrapper: queryWrapper });

      await waitFor(() => expect(result.current.session?.id).toBe('renewed-user'));
      expect(getSession).toHaveBeenCalledTimes(2);
      expect(logout).not.toHaveBeenCalled();
      expect(window.sessionStorage.getItem(AUTH_AUTO_LOGIN_SUPPRESSION_STORAGE_KEY)).toBeNull();
    });
  });

  it('uses bounded retries for retryable discovery and session lookup failures', () => {
    renderHook(() => useWebSession());

    const discoveryQuery = mocks.useQuery.mock.calls.find(
      ([options]) => options.queryKey[1] === 'discovery'
    )?.[0] as { retry: (failureCount: number, error: Error) => boolean } | undefined;
    const sessionQuery = mocks.useQuery.mock.calls.find(
      ([options]) => options.queryKey[1] === 'web-session'
    )?.[0] as { retry: unknown } | undefined;

    expect(discoveryQuery?.retry(0, new TypeError('network unavailable'))).toBe(true);
    expect(discoveryQuery?.retry(2, new TypeError('network unavailable'))).toBe(false);
    expect(discoveryQuery?.retry(0, new Error('discovery timed out'))).toBe(false);
    expect(sessionQuery?.retry).toBe(2);
  });

  it('waits for discovery and the session lookup before choosing a login flow', () => {
    discoveryResult = { data: undefined, isPending: true, isError: false };
    sessionResult = { data: undefined, isPending: false, isError: false };

    const login = renderHook(() => useAuthAutoLogin(), { wrapper }).result;
    const tokenStatus = renderHook(() => useAuthTokenStatus()).result;

    expect(login.current.isAuthPending).toBe(true);
    expect(login.current.isAuthError).toBe(false);
    expect(tokenStatus.current).toMatchObject({ isLoading: true, isTokenActive: false });
    expect(window.location.assign).not.toHaveBeenCalled();
  });

  it('exposes discovery failures separately from pending auth', () => {
    discoveryResult = { data: undefined, isPending: false, isError: true };

    const login = renderHook(() => useAuthAutoLogin(), { wrapper }).result;

    expect(login.current.isAuthPending).toBe(false);
    expect(login.current.isAuthError).toBe(true);
    expect(window.location.assign).not.toHaveBeenCalled();
  });

  it('runs discovery and the broker login for a confidential-only deployment with no public client id', async () => {
    // A confidential-only deployment serves the build an issuer but no public client id.
    mocks.authClientId = undefined;
    discoveryResult = {
      data: confidentialAuthentication,
      isPending: false,
      isError: false,
    };
    sessionResult = { data: undefined, isPending: false, isError: false };

    const webSession = renderHook(() => useWebSession()).result;
    renderHook(() => useAuthAutoLogin(), { wrapper });

    expect(webSession.current).toMatchObject({
      authEnabled: true,
      isServerSession: true,
      serverSessionClient: 'confidential',
      isAuthenticated: false,
      isError: false,
    });
    const discoveryQuery = mocks.useQuery.mock.calls.find(
      ([options]) => options.queryKey[1] === 'discovery'
    )?.[0] as { enabled: unknown } | undefined;
    expect(discoveryQuery?.enabled).toBe(true);
    await waitFor(() =>
      expect(window.location.assign).toHaveBeenCalledWith(
        'http://localhost:8080/apis/auth/v2/login?client=confidential&return_to=%2Fstudio%2Fworkspaces%2Fexample%3Ftab%3Dmodels%23details'
      )
    );
  });

  it('skips auth discovery when no browser auth client id or issuer is configured', () => {
    mocks.authClientId = undefined;
    mocks.authAuthority = undefined;
    discoveryResult = { data: undefined, isPending: false, isError: true };
    sessionResult = { data: undefined, isPending: false, isError: false };

    const webSession = renderHook(() => useWebSession()).result;
    const login = renderHook(() => useAuthAutoLogin(), { wrapper }).result;

    expect(webSession.current).toMatchObject({
      authEnabled: false,
      isAuthenticated: false,
      isLoading: false,
      isError: false,
      isServerSession: false,
    });
    expect(login.current.isAuthPending).toBe(false);
    expect(login.current.isAuthError).toBe(false);
    expect(window.location.assign).not.toHaveBeenCalled();

    const discoveryQuery = mocks.useQuery.mock.calls.find(
      ([options]) => options.queryKey[1] === 'discovery'
    )?.[0] as { enabled: unknown } | undefined;
    expect(discoveryQuery?.enabled).toBe(false);
  });

  it('keeps env-configured direct OIDC login when discovery reports auth disabled', async () => {
    mockAuthState.isAuthenticated = false;
    discoveryResult = { data: { authEnabled: false }, isPending: false, isError: false };
    sessionResult = { data: undefined, isPending: false, isError: false };

    renderHook(() => useAuthAutoLogin(), { wrapper });

    await waitFor(() =>
      expect(mockSigninRedirect).toHaveBeenCalledWith({
        state: {
          path: '/workspaces/example',
          search: '?tab=models',
        },
      })
    );
    expect(window.location.assign).not.toHaveBeenCalled();
  });

  it('exposes session lookup failures separately from pending auth', () => {
    sessionResult = { data: undefined, isPending: false, isError: true };

    const login = renderHook(() => useAuthAutoLogin(), { wrapper }).result;

    expect(login.current.isAuthPending).toBe(false);
    expect(login.current.isAuthError).toBe(true);
    expect(window.location.assign).not.toHaveBeenCalled();
  });

  it('revokes the server session with the Studio source and returns to Studio', async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(null, { status: 204 }));
    vi.stubGlobal('fetch', fetchMock);
    const { result } = renderHook(() => useAuthSignOut());

    await act(() => result.current());

    const request = fetchMock.mock.calls[0]?.[1] as RequestInit | undefined;
    expect(fetchMock).toHaveBeenCalledWith(
      'http://localhost:8080/apis/auth/v2/logout',
      expect.any(Object)
    );
    expect(request?.credentials).toBe('include');
    expect(new Headers(request?.headers).get('X-Source')).toBe('NeMo Studio');
    expect(window.sessionStorage.getItem(AUTH_AUTO_LOGIN_SUPPRESSION_STORAGE_KEY)).toBe('true');
    expect(mocks.removeQueries).toHaveBeenCalledWith({ queryKey: WEB_SESSION_QUERY_KEY });
    expect(window.location.assign).toHaveBeenCalledWith('/studio/');
  });

  it('keeps local session state and notifies the user when server-session sign-out fails', async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(null, { status: 503 }));
    vi.stubGlobal('fetch', fetchMock);
    const { result } = renderHook(() => useAuthSignOut());

    await act(() => result.current());

    expect(mocks.toastError).toHaveBeenCalledWith('Unable to sign out. Please try again.');
    expect(window.sessionStorage.getItem(AUTH_AUTO_LOGIN_SUPPRESSION_STORAGE_KEY)).toBe(
      SIGN_OUT_REQUESTED
    );
    expect(mocks.removeQueries).not.toHaveBeenCalled();
    expect(window.location.assign).not.toHaveBeenCalled();
  });

  it('ends a stalled server-session sign-out when its deadline expires', async () => {
    const controller = new AbortController();
    const timeout = vi.spyOn(AbortSignal, 'timeout').mockReturnValue(controller.signal);
    const fetchMock = vi.fn(
      (_url: string, request: RequestInit) =>
        new Promise<Response>((_resolve, reject) => {
          request.signal?.addEventListener('abort', () => reject(controller.signal.reason), {
            once: true,
          });
        })
    );
    vi.stubGlobal('fetch', fetchMock);
    const { result } = renderHook(() => useAuthSignOut());

    try {
      const signOut = result.current();
      await waitFor(() => expect(fetchMock).toHaveBeenCalledOnce());
      expect(timeout).toHaveBeenCalledWith(10_000);
      expect(fetchMock.mock.calls[0]?.[1].signal).toBe(controller.signal);

      await act(async () => {
        controller.abort(new DOMException('Sign-out timed out', 'TimeoutError'));
        await signOut;
      });

      expect(mocks.toastError).toHaveBeenCalledWith('Unable to sign out. Please try again.');
      expect(window.sessionStorage.getItem(AUTH_AUTO_LOGIN_SUPPRESSION_STORAGE_KEY)).toBe(
        SIGN_OUT_REQUESTED
      );
      expect(mocks.removeQueries).not.toHaveBeenCalled();
      expect(window.location.assign).not.toHaveBeenCalled();
    } finally {
      timeout.mockRestore();
    }
  });

  it('preserves explicit sign-out across a reload and a lost logout response', async () => {
    let dropLogoutResponse!: () => void;
    const logoutResponse = new Promise<Response>((_resolve, reject) => {
      dropLogoutResponse = () => reject(new TypeError('Connection lost'));
    });
    const fetchMock = vi.fn().mockReturnValue(logoutResponse);
    vi.stubGlobal('fetch', fetchMock);
    const { result: signOut } = renderHook(() => useAuthSignOut());

    const logout = signOut.current();
    expect(window.sessionStorage.getItem(AUTH_AUTO_LOGIN_SUPPRESSION_STORAGE_KEY)).toBe(
      SIGN_OUT_REQUESTED
    );
    await waitFor(() => expect(fetchMock).toHaveBeenCalledOnce());

    // A reloaded tab can still see the old session before revocation takes effect.
    const { result: login, rerender } = renderHook(() => useAuthAutoLogin(), { wrapper });
    expect(login.current.isSignedOut).toBe(false);
    expect(window.sessionStorage.getItem(AUTH_AUTO_LOGIN_SUPPRESSION_STORAGE_KEY)).toBe(
      SIGN_OUT_REQUESTED
    );

    await act(async () => {
      dropLogoutResponse();
      await logout;
    });
    sessionResult = { data: null, isPending: false, isError: false };
    rerender();

    expect(login.current.isSignedOut).toBe(true);
    expect(window.location.assign).not.toHaveBeenCalled();

    act(() => login.current.signIn());
    expect(window.sessionStorage.getItem(AUTH_AUTO_LOGIN_SUPPRESSION_STORAGE_KEY)).toBeNull();
  });

  it('retains the direct public-client sign-out flow', async () => {
    discoveryResult = {
      data: { authEnabled: true },
      isPending: false,
      isError: false,
    };
    const { result } = renderHook(() => useAuthSignOut());

    await act(() => result.current());

    expect(mockSignoutRedirect).toHaveBeenCalledOnce();
    expect(mocks.removeQueries).not.toHaveBeenCalled();
  });
});

describe('direct ID-token sign-in', () => {
  const Wrapper = ({ children }: { children: ReactNode }) => (
    <MemoryRouter initialEntries={['/workspaces/example']}>
      <IdTokenLifecycleProvider>{children}</IdTokenLifecycleProvider>
    </MemoryRouter>
  );
  const initialUser = { ...mockAuthState.user };
  const now = 1_750_000_000;
  const idToken = (exp: number): string =>
    `eyJhbGciOiJSUzI1NiJ9.${btoa(JSON.stringify({ exp }))}.signature`;

  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(now * 1000);
    mocks.useQuery.mockReturnValue({
      data: { authEnabled: true },
      isPending: false,
      isError: false,
    });
    mockAuthState.user = {
      ...initialUser,
      id_token: idToken(now + 120),
      profile: { ...initialUser.profile, exp: now + 120 },
      expires_at: now - 1,
    };
    mockAuthState.isAuthenticated = false;
    mockAuthState.signinSilent.mockReset();
    mockSigninRedirect.mockReset();
  });

  afterEach(() => {
    Object.assign(mockAuthState, { error: undefined });
    mockAuthState.user = initialUser;
    mockAuthState.isAuthenticated = true;
    vi.useRealTimers();
  });

  it('keeps Studio signed in when the access token expires first', () => {
    const login = renderHook(() => useAuthAutoLogin(), { wrapper: Wrapper }).result;
    const status = renderHook(() => useAuthTokenStatus(), { wrapper: Wrapper }).result;

    expect(login.current.isAuthPending).toBe(false);
    expect(status.current.isTokenActive).toBe(true);
    expect(status.current.expiresAt).toEqual(new Date((now + 120) * 1000));
    expect(mockSigninRedirect).not.toHaveBeenCalled();
  });

  it('requires sign-in at ID-token expiry when silent renewal only replaces the access token', async () => {
    mockAuthState.isAuthenticated = true;
    mockAuthState.user.expires_at = now + 3600;
    mockAuthState.signinSilent.mockImplementation(async () => {
      mockAuthState.user = { ...mockAuthState.user, access_token: 'new-access-token' };
      return mockAuthState.user;
    });
    const { result, rerender } = renderHook(
      () => ({ login: useAuthAutoLogin(), status: useAuthTokenStatus() }),
      { wrapper: Wrapper }
    );

    await act(() => vi.advanceTimersByTimeAsync(60_000));
    expect(mockAuthState.signinSilent).toHaveBeenCalledOnce();
    rerender();
    expect(result.current.status.isTokenActive).toBe(true);
    expect(result.current.login.isSignedOut).toBe(false);

    await act(() => vi.advanceTimersByTimeAsync(60_000));
    expect(result.current.login.isSignedOut).toBe(true);
    expect(result.current.login.isAuthPending).toBe(false);
    expect(result.current.status.isTokenActive).toBe(false);
    expect(mockSigninRedirect).not.toHaveBeenCalled();
    expect(mockAuthState.signinSilent).toHaveBeenCalledOnce();
  });

  it.each([
    ['temporary provider refusal', new ErrorResponse({ error: 'temporarily_unavailable' }), 2],
    ['refresh timeout', new ErrorTimeout(), 1],
    ['invalid refresh token', new ErrorResponse({ error: 'invalid_grant' }), 1],
  ])('bounds renewal attempts after %s', async (_reason, error, expectedCalls) => {
    mockAuthState.signinSilent.mockResolvedValue(null);
    const { result, rerender } = renderHook(() => useAuthAutoLogin(), { wrapper: Wrapper });

    await act(() => vi.advanceTimersByTimeAsync(60_000));
    expect(mockAuthState.signinSilent).toHaveBeenCalledOnce();

    const authError = {
      name: error.name,
      message: error.message,
      source: 'signinSilent',
      innerError: error,
    };
    Object.assign(mockAuthState, { error: authError });
    rerender();
    await act(() => vi.advanceTimersByTimeAsync(5_000));
    expect(mockAuthState.signinSilent).toHaveBeenCalledTimes(expectedCalls);
    expect(result.current.isSignedOut).toBe(false);

    Object.assign(mockAuthState, { error: { ...authError } });
    rerender();
    await act(() => vi.advanceTimersByTimeAsync(55_000));
    expect(result.current.isSignedOut).toBe(true);
    expect(mockAuthState.signinSilent).toHaveBeenCalledTimes(expectedCalls);
  });

  it('waits for connectivity before starting renewal', async () => {
    const online = vi.spyOn(window.navigator, 'onLine', 'get').mockReturnValue(false);
    mockAuthState.signinSilent.mockResolvedValue(mockAuthState.user);
    try {
      renderHook(() => useAuthAutoLogin(), { wrapper: Wrapper });
      await act(() => vi.advanceTimersByTimeAsync(60_000));
      expect(mockAuthState.signinSilent).not.toHaveBeenCalled();

      online.mockReturnValue(true);
      act(() => window.dispatchEvent(new Event('online')));
      expect(mockAuthState.signinSilent).toHaveBeenCalledOnce();
    } finally {
      online.mockRestore();
    }
  });

  it('renews after Studio leaves the sign-in callback without re-rendering the provider', async () => {
    const authParams = vi.mocked(hasAuthParams).mockReturnValue(true);
    mockAuthState.signinSilent.mockResolvedValue(mockAuthState.user);
    try {
      renderHook(() => useAuthTokenStatus(), { wrapper: Wrapper });
      authParams.mockReturnValue(false);

      await act(() => vi.advanceTimersByTimeAsync(60_000));
      expect(mockAuthState.signinSilent).toHaveBeenCalledOnce();
    } finally {
      authParams.mockReturnValue(false);
    }
  });

  it('resumes renewal when Studio leaves the sign-in callback after the renewal deadline', async () => {
    const authParams = vi.mocked(hasAuthParams).mockReturnValue(true);
    mockAuthState.signinSilent.mockResolvedValue(mockAuthState.user);
    try {
      renderHook(() => useAuthTokenStatus(), { wrapper: Wrapper });
      await act(() => vi.advanceTimersByTimeAsync(60_000));
      expect(mockAuthState.signinSilent).not.toHaveBeenCalled();

      authParams.mockReturnValue(false);
      await act(() => vi.advanceTimersByTimeAsync(1_000));
      expect(mockAuthState.signinSilent).toHaveBeenCalledOnce();
    } finally {
      authParams.mockReturnValue(false);
    }
  });

  it('renews a different ID token with the same expiry as an already attempted token', async () => {
    mockAuthState.signinSilent.mockResolvedValue(null);
    const { rerender } = renderHook(() => useAuthTokenStatus(), { wrapper: Wrapper });
    await act(() => vi.advanceTimersByTimeAsync(60_000));
    expect(mockAuthState.signinSilent).toHaveBeenCalledOnce();

    mockAuthState.user = {
      ...mockAuthState.user,
      id_token: `${idToken(now + 120)}-replacement`,
    };
    rerender();

    await act(() => vi.advanceTimersByTimeAsync(30_000));
    expect(mockAuthState.signinSilent).toHaveBeenCalledTimes(2);
  });

  it('uses the replacement ID token expiry after successful silent renewal', async () => {
    mockAuthState.signinSilent.mockImplementation(async () => {
      mockAuthState.user = {
        ...mockAuthState.user,
        id_token: idToken(now + 240),
        profile: { ...mockAuthState.user.profile, exp: now + 240 },
      };
      return mockAuthState.user;
    });
    const { result, rerender } = renderHook(
      () => ({ login: useAuthAutoLogin(), status: useAuthTokenStatus() }),
      { wrapper: Wrapper }
    );

    await act(() => vi.advanceTimersByTimeAsync(60_000));
    expect(mockAuthState.signinSilent).toHaveBeenCalledOnce();
    rerender();
    await act(() => vi.advanceTimersByTimeAsync(60_000));
    expect(result.current.login.isSignedOut).toBe(false);
    expect(result.current.status.expiresAt).toEqual(new Date((now + 240) * 1000));
    expect(mockAuthState.signinSilent).toHaveBeenCalledOnce();
  });
});
