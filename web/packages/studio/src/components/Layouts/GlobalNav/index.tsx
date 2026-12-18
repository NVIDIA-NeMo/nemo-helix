// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ChevronDoubleLeft, ChevronDoubleRight } from '@nemo/icons/icons';
import { AppBar, Button, Flex, Stack, Text, Tooltip } from '@nvidia/foundations-react-core';
import { Breadcrumbs } from '@studio/components/Breadcrumbs';
import { CommandPaletteTrigger } from '@studio/components/CommandPalette/CommandPaletteTrigger';
import { useRegisterCommands } from '@studio/components/CommandPalette/hooks';
import { TOGGLE_SIDEBAR_SHORTCUT } from '@studio/components/CommandPalette/shortcuts';
import type { StudioCommand } from '@studio/components/CommandPalette/types';
import { DocumentationLink } from '@studio/components/Layouts/GlobalNav/components/DocumentationLink';
import { HelixVersion } from '@studio/components/Layouts/GlobalNav/components/HelixVersion';
import { ThemeSwitch } from '@studio/components/Layouts/GlobalNav/components/ThemeSwitch';
import { UserPopover } from '@studio/components/UserPopover';
import { COMMAND_PALETTE_ENABLED, FLAG_OVERRIDES_ENABLED } from '@studio/constants/environment';
import { ROUTES } from '@studio/constants/routes';
import { useWorkspaceFromPathIfExists } from '@studio/hooks/useWorkspaceFromPath';
import { AssistantTopBarChat } from '@studio/routes/agents/AssistantChatRoute/AssistantTopBarChat';
import { getWorkspaceDetailsDefaultRoute } from '@studio/routes/utils';
import { useSidebarState } from '@studio/util/hooks/useSidebarState';
import { lazy, Suspense, useMemo, type FC, type ReactNode } from 'react';
import { Link, matchPath, useLocation } from 'react-router';

const WelcomeTour = lazy(() =>
  import('@studio/components/WelcomeTour').then((m) => ({ default: m.WelcomeTour }))
);

// Lazy so the flag editor never enters a bundle for a deployment that has
// overrides turned off.
const FeatureFlagPanel = lazy(() =>
  import('@studio/components/FeatureFlagPanel').then((m) => ({ default: m.FeatureFlagPanel }))
);

interface Props {
  sideNav?: (collapsed: boolean) => ReactNode;
}

interface GlobalNavContentProps extends Props {
  isDashboardRoute: boolean;
  isAssistantChatRoute: boolean;
}

const GlobalNavContent: FC<GlobalNavContentProps> = ({
  sideNav,
  isDashboardRoute,
  isAssistantChatRoute,
}) => {
  const workspace = useWorkspaceFromPathIfExists();
  const { expanded, toggle } = useSidebarState(!isAssistantChatRoute);
  const shouldMountAssistantTopBarChat = !isDashboardRoute && !isAssistantChatRoute;
  const sidebarBackground = isAssistantChatRoute
    ? 'bg-surface-sunken dark:bg-surface-base'
    : 'bg-surface-navigation';

  const toggleLabel = expanded ? 'Collapse sidebar' : 'Expand sidebar';
  const sidebarCommands = useMemo<StudioCommand[]>(
    () =>
      sideNav
        ? [
            {
              id: 'view.toggle-sidebar',
              title: toggleLabel,
              section: 'Actions',
              keywords: ['sidebar', 'navigation', 'collapse', 'expand'],
              shortcut: TOGGLE_SIDEBAR_SHORTCUT,
              perform: toggle,
            },
          ]
        : [],
    [sideNav, toggleLabel, toggle]
  );
  useRegisterCommands(sidebarCommands);
  const ToggleSidebarButton = (
    <Tooltip slotContent={toggleLabel} side="right">
      <Button
        kind="tertiary"
        size="small"
        aria-label={toggleLabel}
        onClick={toggle}
        disabled={!sideNav}
      >
        {expanded ? <ChevronDoubleLeft /> : <ChevronDoubleRight />}
      </Button>
    </Tooltip>
  );

  return (
    <>
      <Flex
        className={`[grid-area:logobar] ${sidebarBackground} transition-colors border-r border-b border-base ${expanded ? 'pl-4 pr-2' : ''}`}
        align="center"
        gap="density-md"
        justify={expanded ? 'between' : 'center'}
      >
        {expanded && (
          <Stack direction="row" align="center" gap="density-sm" asChild>
            <Link to={workspace ? getWorkspaceDetailsDefaultRoute(workspace) : '/'}>
              <Text kind="label/bold/md">NeMo Studio</Text>
            </Link>
          </Stack>
        )}
        {ToggleSidebarButton}
      </Flex>
      <AppBar
        className="[grid-area:navbar] transition-colors"
        slotStart={
          <Flex gap="density-md" align="center" data-tour="nav-workspace">
            <Breadcrumbs />
          </Flex>
        }
        slotEnd={
          <Flex gap="density-md" align="center">
            {COMMAND_PALETTE_ENABLED ? <CommandPaletteTrigger /> : null}
            <Suspense>
              <WelcomeTour />
            </Suspense>
            {shouldMountAssistantTopBarChat && <AssistantTopBarChat />}
            {FLAG_OVERRIDES_ENABLED && (
              <Suspense>
                <FeatureFlagPanel />
              </Suspense>
            )}
            <ThemeSwitch />
            <DocumentationLink />
            <UserPopover />
          </Flex>
        }
      />
      {sideNav && (
        <Stack
          className={`h-full max-h-[calc(100vh-var(--nv-app-bar-height))] [grid-area:sidebar] ${sidebarBackground} ${isAssistantChatRoute ? '[&_.nv-vertical-nav-root]:bg-transparent!' : ''}`}
          data-tour="sidebar"
        >
          <div className="min-h-0 flex-1 overflow-y-auto">{sideNav(!expanded)}</div>
          {expanded ? (
            <div className="border-r border-base">
              <HelixVersion />
            </div>
          ) : null}
        </Stack>
      )}
    </>
  );
};

export const GlobalNav: FC<Props> = ({ sideNav }) => {
  const location = useLocation();
  const isDashboardRoute =
    matchPath({ path: ROUTES.workspace.dashboard, end: true }, location.pathname) !== null;
  const isAssistantChatRoute =
    matchPath({ path: ROUTES.workspace.assistantChat, end: true }, location.pathname) !== null;

  return (
    <GlobalNavContent
      key={isAssistantChatRoute ? 'assistant' : 'default'}
      sideNav={sideNav}
      isDashboardRoute={isDashboardRoute}
      isAssistantChatRoute={isAssistantChatRoute}
    />
  );
};
