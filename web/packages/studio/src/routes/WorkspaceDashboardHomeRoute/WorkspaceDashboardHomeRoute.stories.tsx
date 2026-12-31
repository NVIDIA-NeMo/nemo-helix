// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { GradientBackground } from '@nemo/common/src/components/GradientBackground';
import { ToastProvider } from '@nemo/common/src/providers/toast/ToastProvider';
import { PageHeader, Stack } from '@nvidia/foundations-react-core';
import type { Meta, StoryObj } from '@storybook/react';
import { QuickstartSection } from '@studio/routes/WorkspaceDashboardHomeRoute/QuickstartSection';
import { StatTileRow } from '@studio/routes/WorkspaceDashboardHomeRoute/StatTileRow';
import { http, HttpResponse } from 'msw';
import type { FC } from 'react';
import { AuthContext, type AuthContextProps } from 'react-oidc-context';

/** Auth off: no signed-in user. */
const signedOut = { user: null } as unknown as AuthContextProps;

/**
 * Every StatTile/Quickstart action fetches a `total_results` count from a
 * different service — this generic handler answers any of them so the story
 * can focus on flag behavior instead of per-endpoint fixtures.
 */
const genericTotalResultsHandler = http.get('*', () =>
  HttpResponse.json({
    data: [],
    pagination: { page: 1, page_size: 1, total_pages: 1, total_results: 7 },
  })
);

interface DashboardFlagsArgs {
  agentsEnabled: boolean;
  evalsEnabled: boolean;
  experimentEnabled: boolean;
  intakeEnabled: boolean;
  datasetsEnabled: boolean;
  deploymentsEnabled: boolean;
}

/**
 * Mirrors `WorkspaceDashboardHomeRoute`, but with every feature flag lifted to
 * a prop so Storybook controls can drive them — the real route always reads
 * the live flags from `@studio/constants/environment` instead.
 */
const DashboardFlagsPreview: FC<DashboardFlagsArgs> = ({
  agentsEnabled,
  evalsEnabled,
  experimentEnabled,
  intakeEnabled,
  datasetsEnabled,
  deploymentsEnabled,
}) => (
  <GradientBackground>
    <Stack gap="density-3xl" padding="density-2xl" className="relative">
      <PageHeader slotHeading="Dashboard" />
      <StatTileRow
        workspace="acme"
        agentsEnabled={agentsEnabled}
        evalsEnabled={evalsEnabled}
        experimentEnabled={experimentEnabled}
      />
      <QuickstartSection
        workspace="acme"
        agentsEnabled={agentsEnabled}
        evalsEnabled={evalsEnabled}
        intakeEnabled={intakeEnabled}
        experimentEnabled={experimentEnabled}
        datasetsEnabled={datasetsEnabled}
        deploymentsEnabled={deploymentsEnabled}
      />
    </Stack>
  </GradientBackground>
);

const meta = {
  title: 'Routes/WorkspaceDashboardHomeRoute/Feature Flags',
  component: DashboardFlagsPreview,
  parameters: {
    msw: { handlers: [genericTotalResultsHandler] },
  },
  // QuickstartSection's "Try a Sample Agent" modal reads auth and raises toasts.
  decorators: [
    (Story) => (
      <AuthContext.Provider value={signedOut}>
        <ToastProvider>
          <Story />
        </ToastProvider>
      </AuthContext.Provider>
    ),
  ],
  argTypes: {
    agentsEnabled: { control: 'boolean', name: 'agentsEnabled' },
    evalsEnabled: { control: 'boolean', name: 'EVALS_ENABLED' },
    experimentEnabled: { control: 'boolean', name: 'EXPERIMENT_ENABLED' },
    intakeEnabled: { control: 'boolean', name: 'INTAKE_ENABLED' },
    datasetsEnabled: { control: 'boolean', name: 'datasetsEnabled' },
    deploymentsEnabled: { control: 'boolean', name: 'deploymentsEnabled' },
  },
} satisfies Meta<typeof DashboardFlagsPreview>;

export default meta;
type Story = StoryObj<typeof meta>;

const ALL_ENABLED: DashboardFlagsArgs = {
  agentsEnabled: true,
  evalsEnabled: true,
  experimentEnabled: true,
  intakeEnabled: true,
  datasetsEnabled: true,
  deploymentsEnabled: true,
};

/** Toggle any control below to see how the dashboard reacts. */
export const AllFlagsEnabled: Story = {
  args: ALL_ENABLED,
};

export const ExperimentsDisabled: Story = {
  args: { ...ALL_ENABLED, experimentEnabled: false },
};

export const DeploymentsDisabled: Story = {
  args: { ...ALL_ENABLED, deploymentsEnabled: false },
};

/**
 * Only Agents is on — every other flagged StatTile and Quickstart panel/action disappears.
 * Custom Models and Customize Models have no flag, so they always show.
 */
export const AgentsOnly: Story = {
  args: {
    agentsEnabled: true,
    evalsEnabled: false,
    experimentEnabled: false,
    intakeEnabled: false,
    datasetsEnabled: false,
    deploymentsEnabled: false,
  },
};

/** Every flag off — only the unflagged Custom Models tile and Customize Models panel remain. */
export const AllFlagsDisabled: Story = {
  args: {
    agentsEnabled: false,
    evalsEnabled: false,
    experimentEnabled: false,
    intakeEnabled: false,
    datasetsEnabled: false,
    deploymentsEnabled: false,
  },
};
