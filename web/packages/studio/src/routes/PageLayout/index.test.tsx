// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { PageLayout } from '@studio/routes/PageLayout';
import { render, screen } from '@testing-library/react';
import type { ReactNode } from 'react';

const mocks = vi.hoisted(() => ({
  useAuthAutoLogin: vi.fn(),
  workspace: undefined as string | undefined,
  paletteMounts: 0,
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

vi.mock('@studio/components/Layouts/GlobalNav', () => ({ GlobalNav: () => null }));
vi.mock('@studio/components/Layouts/SuspenseOutlet', () => ({ SuspenseOutlet: () => null }));
vi.mock('@studio/routes/RootLayout/WorkspaceGuard', () => ({
  WorkspaceGuard: ({ children }: { children: ReactNode }) => children,
}));

vi.mock('@studio/providers/auth', () => ({
  useAuthAutoLogin: mocks.useAuthAutoLogin,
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

    // The assistant provider is keyed by workspace; the palette must sit outside it, or its
    // session-only settings are lost on every switch.
    mocks.workspace = 'second';
    rerender(<PageLayout />);

    expect(mocks.paletteMounts).toBe(1);
  });
});
