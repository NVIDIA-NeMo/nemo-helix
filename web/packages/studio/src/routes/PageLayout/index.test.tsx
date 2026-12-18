// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { PageLayout } from '@studio/routes/PageLayout';
import { act, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import type { ReactNode } from 'react';
import { MemoryRouter } from 'react-router';

const mocks = vi.hoisted(() => ({
  useAuthAutoLogin: vi.fn(),
  signOut: vi.fn(),
  workspace: undefined as string | undefined,
  paletteMounts: 0,
  bannerMounts: 0,
}));

vi.mock('@studio/constants/environment', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@studio/constants/environment')>()),
  ASSISTANT_STUDIO_ENABLED: true,
  COMMAND_PALETTE_ENABLED: true,
}));

vi.mock('@studio/components/CommandPalette', async () => {
  const { useEffect } = await import('react');
  return {
    CommandPaletteRoot: ({ children }: { children: ReactNode }) => {
      useEffect(() => {
        mocks.paletteMounts += 1;
      }, []);
      return children;
    },
  };
});

vi.mock('@studio/routes/agents/AssistantChatRoute/context/AssistantChatProvider', () => ({
  AssistantChatProvider: ({ children }: { children: ReactNode }) => children,
}));

// The provider above is a pass-through, so the real launcher would have no chat context to read.
vi.mock('@studio/components/HelixAssistant', () => ({ HelixAssistant: () => null }));
vi.mock('@studio/components/HelixAssistant/AssistantAvailabilityGate', () => ({
  AssistantAvailabilityGate: ({ children }: { children: ReactNode }) => children,
}));
vi.mock('@studio/components/Layouts/ConnectionBanner', async () => {
  const { useEffect } = await import('react');
  return {
    ConnectionBanner: () => {
      useEffect(() => {
        mocks.bannerMounts += 1;
      }, []);
      return null;
    },
  };
});
vi.mock('@studio/components/Layouts/GlobalNav', () => ({ GlobalNav: () => null }));
vi.mock('@studio/components/Layouts/SuspenseOutlet', () => ({ SuspenseOutlet: () => null }));
vi.mock('@studio/routes/RootLayout/WorkspaceGuard', () => ({
  WorkspaceGuard: ({ children }: { children: ReactNode }) => children,
}));

vi.mock('@studio/providers/auth', () => ({
  useAuthAutoLogin: mocks.useAuthAutoLogin,
  useAuthSignOut: () => mocks.signOut,
}));

vi.mock('@studio/providers/auth/useAuthTokenStatus', () => ({
  useAuthTokenStatus: () => ({ isTokenActive: false }),
}));

vi.mock('@studio/providers/workspace', () => ({
  useSelectedWorkspace: () => ({
    selectedWorkspace: undefined,
    isWorkspaceUnauthorized: false,
    isWorkspaceLoading: false,
  }),
}));

vi.mock('@studio/hooks/useWorkspaceFromPath', () => ({
  useWorkspaceFromPathIfExists: () => mocks.workspace,
}));

describe('PageLayout authentication state', () => {
  it('shows progress while authentication discovery is pending', () => {
    mocks.useAuthAutoLogin.mockReturnValue({
      isAuthError: false,
      isAuthPending: true,
      isSignedOut: false,
      signIn: vi.fn(),
    });

    render(<PageLayout />);

    expect(screen.getByRole('main')).toHaveAttribute('aria-busy', 'true');
    expect(screen.getByText('Checking sign-in status...')).toBeInTheDocument();
  });

  it('starts a fresh sign-in from a server-session verification error', async () => {
    const signIn = vi.fn();
    mocks.signOut.mockClear();
    mocks.useAuthAutoLogin.mockReturnValue({
      canSignIn: true,
      canSignOut: true,
      isAuthError: true,
      isAuthPending: false,
      isSignedOut: false,
      signIn,
    });

    render(<PageLayout />, { wrapper: MemoryRouter });

    await userEvent.click(screen.getByRole('button', { name: 'Sign in' }));

    expect(signIn).toHaveBeenCalledOnce();
    expect(mocks.signOut).not.toHaveBeenCalled();
  });

  it('lets the user sign out from a server-session verification error', async () => {
    mocks.useAuthAutoLogin.mockReturnValue({
      canSignIn: true,
      canSignOut: true,
      isAuthError: true,
      isAuthPending: false,
      isSignedOut: false,
      signIn: vi.fn(),
    });
    let finishSignOut!: () => void;
    mocks.signOut.mockImplementationOnce(
      () =>
        new Promise<void>((resolve) => {
          finishSignOut = resolve;
        })
    );

    render(<PageLayout />, { wrapper: MemoryRouter });

    expect(screen.getByText('Unable to verify session')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Refresh Page' })).toBeEnabled();
    await userEvent.click(screen.getByRole('button', { name: 'Sign out' }));

    expect(mocks.signOut).toHaveBeenCalledOnce();
    expect(screen.getByRole('button', { name: /Signing out/ })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Refresh Page' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Sign in' })).toBeDisabled();

    await act(async () => finishSignOut());
    expect(screen.getByRole('button', { name: 'Sign out' })).toBeEnabled();
    expect(screen.getByRole('button', { name: 'Refresh Page' })).toBeEnabled();
    expect(screen.getByRole('button', { name: 'Sign in' })).toBeEnabled();
  });

  it('offers refresh when Studio cannot determine a sign-in or sign-out flow', () => {
    mocks.useAuthAutoLogin.mockReturnValue({
      canSignIn: false,
      canSignOut: false,
      isAuthError: true,
      isAuthPending: false,
      isSignedOut: false,
      signIn: vi.fn(),
    });

    render(<PageLayout />, { wrapper: MemoryRouter });

    expect(screen.getByRole('button', { name: 'Refresh Page' })).toBeEnabled();
    expect(screen.queryByRole('button', { name: 'Sign out' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Sign in' })).not.toBeInTheDocument();
  });
});

describe('PageLayout command palette', () => {
  it('keeps the palette mounted across workspace switches', () => {
    mocks.useAuthAutoLogin.mockReturnValue({
      isAuthError: false,
      isAuthPending: false,
      isSignedOut: false,
      signIn: vi.fn(),
    });
    mocks.paletteMounts = 0;
    mocks.workspace = 'first';
    const { rerender } = render(<PageLayout />);

    // The assistant provider is keyed by workspace; the palette must sit outside it, or it
    // remounts on every switch.
    mocks.workspace = 'second';
    rerender(<PageLayout />);

    expect(mocks.paletteMounts).toBe(1);
  });
});

describe('PageLayout connection banner', () => {
  it('stays mounted on the session error view so recovery can clear the error', () => {
    mocks.useAuthAutoLogin.mockReturnValue({
      canSignIn: true,
      canSignOut: true,
      isAuthError: true,
      isAuthPending: false,
      isSignedOut: false,
      signIn: vi.fn(),
    });
    mocks.bannerMounts = 0;

    render(<PageLayout />, { wrapper: MemoryRouter });

    // The session query fails when the server is down; its recovery refetch is driven by the banner's probe.
    expect(screen.getByText('Unable to verify session')).toBeInTheDocument();
    expect(mocks.bannerMounts).toBe(1);
  });

  it('keeps the banner mounted across workspace switches', () => {
    mocks.useAuthAutoLogin.mockReturnValue({
      isAuthError: false,
      isAuthPending: false,
      isSignedOut: false,
      signIn: vi.fn(),
    });
    mocks.bannerMounts = 0;
    mocks.workspace = 'first';
    const { rerender } = render(<PageLayout />);

    // A remount resets the hook's unreachable state and stops its recovery polling mid-outage.
    mocks.workspace = 'second';
    rerender(<PageLayout />);

    expect(mocks.bannerMounts).toBe(1);
  });
});
