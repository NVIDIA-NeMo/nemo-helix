// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ErrorMessage } from '@nemo/common/src/components/ErrorMessage';
import { LoadingButton } from '@nemo/common/src/components/LoadingButton';
import { IconError, Enter, Refresh } from '@nemo/icons/icons';
import { Button, Flex, Spinner, Text } from '@nvidia/foundations-react-core';
import { CommandPaletteRoot } from '@studio/components/CommandPalette';
import { HelixAssistant } from '@studio/components/HelixAssistant';
import { AssistantAvailabilityGate } from '@studio/components/HelixAssistant/AssistantAvailabilityGate';
import { ConnectionBanner } from '@studio/components/Layouts/ConnectionBanner';
import { GlobalNav } from '@studio/components/Layouts/GlobalNav';
import { SuspenseOutlet } from '@studio/components/Layouts/SuspenseOutlet';
import { ASSISTANT_STUDIO_ENABLED, COMMAND_PALETTE_ENABLED } from '@studio/constants/environment';
import { useWorkspaceFromPathIfExists } from '@studio/hooks/useWorkspaceFromPath';
import { useAuthAutoLogin, useAuthSignOut } from '@studio/providers/auth';
import { useAuthTokenStatus } from '@studio/providers/auth/useAuthTokenStatus';
import { useSelectedWorkspace } from '@studio/providers/workspace';
import { AssistantChatProvider } from '@studio/routes/agents/AssistantChatRoute/context/AssistantChatProvider';
import { WorkspaceGuard } from '@studio/routes/RootLayout/WorkspaceGuard';
import { useState, type ReactNode } from 'react';

const SignedOutView = ({ onSignIn }: { onSignIn: () => void }) => (
  <main className="flex min-h-screen items-center justify-center bg-surface-sunken px-6 text-primary">
    <Flex className="w-full max-w-[420px] flex-col items-center gap-4 text-center">
      <Text asChild kind="body/bold/2xl">
        <h1>Signed out</h1>
      </Text>
      <Text kind="body/regular/md" color="secondary">
        Your Studio session has ended.
      </Text>
      <Button color="brand" onClick={onSignIn}>
        <Enter size="16" />
        Sign in
      </Button>
    </Flex>
  </main>
);

const AuthErrorView = ({
  canSignIn,
  canSignOut,
  onSignIn,
}: {
  canSignIn: boolean;
  canSignOut: boolean;
  onSignIn: () => void;
}) => {
  const signOut = useAuthSignOut();
  const [isSigningOut, setIsSigningOut] = useState(false);

  const handleSignOut = async () => {
    setIsSigningOut(true);
    try {
      await signOut();
    } finally {
      setIsSigningOut(false);
    }
  };

  return (
    <main className="min-h-0 flex-1 overflow-y-auto bg-surface-sunken text-primary">
      <ErrorMessage
        height="100%"
        header="Unable to verify session"
        message={
          canSignIn
            ? "Studio couldn't check your sign-in status. Refresh the page to try again, or sign in again."
            : "Studio couldn't check your sign-in status. Refresh the page to try again."
        }
        slotMedia={<IconError className="size-16 stroke-2 text-feedback-danger" />}
        slotFooter={
          <Flex gap="density-sm" justify="center" className="flex-wrap">
            <Button color="brand" disabled={isSigningOut} onClick={() => window.location.reload()}>
              <Refresh size="16" />
              Refresh Page
            </Button>
            {canSignIn && (
              <Button color="neutral" kind="secondary" disabled={isSigningOut} onClick={onSignIn}>
                <Enter size="16" />
                Sign in
              </Button>
            )}
            {canSignOut && (
              <LoadingButton
                color="neutral"
                kind="secondary"
                loading={isSigningOut}
                onClick={handleSignOut}
              >
                {isSigningOut ? 'Signing out…' : 'Sign out'}
              </LoadingButton>
            )}
          </Flex>
        }
      />
    </main>
  );
};

const AuthPendingView = () => (
  <main
    aria-busy="true"
    className="flex min-h-screen items-center justify-center bg-surface-sunken text-primary"
  >
    <Spinner size="large" description="Checking sign-in status..." />
  </main>
);

export const PageLayout = ({ sideNav }: { sideNav?: (collapsed: boolean) => ReactNode }) => {
  const { canSignIn, canSignOut, isAuthError, isAuthPending, isSignedOut, signIn } =
    useAuthAutoLogin();
  const { isTokenActive } = useAuthTokenStatus();
  const { selectedWorkspace, isWorkspaceUnauthorized, isWorkspaceLoading } = useSelectedWorkspace();
  const workspace = useWorkspaceFromPathIfExists();

  if (isSignedOut) {
    return <SignedOutView onSignIn={signIn} />;
  }

  if (isAuthError) {
    // The banner stays mounted here: the session query fails when the server is down, and the
    // banner's probe is what refetches it on recovery.
    return (
      <div className="flex h-screen flex-col">
        <ConnectionBanner />
        <AuthErrorView canSignIn={canSignIn} canSignOut={canSignOut} onSignIn={signIn} />
      </div>
    );
  }

  if (isAuthPending) {
    return <AuthPendingView />;
  }

  const workspaceCheckActive = isTokenActive && !!selectedWorkspace;
  const hideSideNav = workspaceCheckActive && (isWorkspaceLoading || isWorkspaceUnauthorized);

  const gridAreas = hideSideNav
    ? "[grid-template-areas:'banner_banner''logobar_navbar''content_content']"
    : "[grid-template-areas:'banner_banner''logobar_navbar''sidebar_content']";

  // Rendered as direct grid children; the provider adds no DOM of its own, so
  // it can wrap the page and the floating assistant while keeping a single
  // shared chat runtime alive across workspace navigation.
  const content = (
    <>
      <GlobalNav sideNav={hideSideNav ? undefined : sideNav} />
      <div className="bg-surface-sunken transition-colors relative min-h-0 overflow-y-auto [grid-area:content]">
        <WorkspaceGuard>
          <SuspenseOutlet />
        </WorkspaceGuard>
      </div>
    </>
  );
  // Keyed by workspace, so each workspace gets a fresh chat runtime. The launcher only shows
  // while the assistant agent has a running deployment (see AssistantAvailabilityGate).
  const withAssistant =
    ASSISTANT_STUDIO_ENABLED && workspace ? (
      <AssistantChatProvider key={workspace} workspace={workspace}>
        {content}
        <AssistantAvailabilityGate workspace={workspace}>
          <HelixAssistant />
        </AssistantAvailabilityGate>
      </AssistantChatProvider>
    ) : (
      content
    );
  // Outside the keyed provider, so switching workspaces doesn't remount the palette.
  // It adds no grid cells of its own: its dialogs portal out of the layout.
  const layout = COMMAND_PALETTE_ENABLED ? (
    <CommandPaletteRoot workspaceNav={!hideSideNav}>{withAssistant}</CommandPaletteRoot>
  ) : (
    withAssistant
  );

  return (
    <div
      className={`h-screen relative grid size-full text-primary grid-cols-[auto_minmax(0,1fr)] grid-rows-[auto_auto_minmax(0,1fr)] ${gridAreas}`}
    >
      {/* Outside the workspace-keyed provider: a remount would reset an active outage and stop its recovery polling. */}
      <ConnectionBanner />
      {layout}
    </div>
  );
};
