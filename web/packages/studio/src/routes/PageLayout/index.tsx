// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { CommandPaletteRoot } from '@studio/components/CommandPalette';
import { HelixAssistant } from '@studio/components/HelixAssistant';
import { AssistantAvailabilityGate } from '@studio/components/HelixAssistant/AssistantAvailabilityGate';
import { AuthError } from '@studio/components/Layouts/AuthError';
import { AuthPending } from '@studio/components/Layouts/AuthPending';
import { ConnectionBanner } from '@studio/components/Layouts/ConnectionBanner';
import { GlobalNav } from '@studio/components/Layouts/GlobalNav';
import { SignedOut } from '@studio/components/Layouts/SignedOut';
import { SuspenseOutlet } from '@studio/components/Layouts/SuspenseOutlet';
import { ASSISTANT_STUDIO_ENABLED, COMMAND_PALETTE_ENABLED } from '@studio/constants/environment';
import { useWorkspaceFromPathIfExists } from '@studio/hooks/useWorkspaceFromPath';
import { useAuthAutoLogin } from '@studio/providers/auth';
import { useAuthTokenStatus } from '@studio/providers/auth/useAuthTokenStatus';
import { useSelectedWorkspace } from '@studio/providers/workspace';
import { AssistantChatProvider } from '@studio/routes/agents/AssistantChatRoute/context/AssistantChatProvider';
import { WorkspaceGuard } from '@studio/routes/RootLayout/WorkspaceGuard';
import type { ReactNode } from 'react';

export const PageLayout = ({ sideNav }: { sideNav?: (collapsed: boolean) => ReactNode }) => {
  const { canSignIn, canSignOut, isAuthError, isAuthPending, isSignedOut, signIn } =
    useAuthAutoLogin();
  const { isTokenActive } = useAuthTokenStatus();
  const { selectedWorkspace, isWorkspaceUnauthorized, isWorkspaceLoading } = useSelectedWorkspace();
  const workspace = useWorkspaceFromPathIfExists();

  if (isSignedOut) {
    return <SignedOut onSignIn={signIn} />;
  }

  if (isAuthError) {
    // The banner stays mounted here: the session query fails when the server is down, and the
    // banner's probe is what refetches it on recovery.
    return (
      <div className="flex h-screen flex-col">
        <ConnectionBanner />
        <AuthError canSignIn={canSignIn} canSignOut={canSignOut} onSignIn={signIn} />
      </div>
    );
  }

  if (isAuthPending) {
    return <AuthPending />;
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
