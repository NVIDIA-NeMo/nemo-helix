// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Flex } from '@nvidia/foundations-react-core';
import type { Meta, StoryObj } from '@storybook/react';
import { UserMenu } from '@studio/components/UserMenu';

const meta = {
  component: UserMenu,
  title: 'Studio/Auth/UserMenu',
  args: {
    profile: { name: 'Ada Lovelace', email: 'ada@example.com' },
    onSignOut: () => {},
    defaultOpen: true,
  },
  // The menu sits at the trailing edge of the nav bar and opens downward.
  decorators: [
    (Story) => (
      <Flex justify="end" className="min-h-[260px]">
        <Story />
      </Flex>
    ),
  ],
} satisfies Meta<typeof UserMenu>;

export default meta;
type Story = StoryObj<typeof meta>;

/** Signed in: name and email, with Sign Out last, below a divider. */
export const SignedIn: Story = {};

/** Telemetry builds add Report a Trace above the account actions. */
export const WithReportTrace: Story = { args: { onReportTrace: () => {} } };

/** Builds that know their version show it as a footer. */
export const WithVersion: Story = { args: { versionLabel: 'v1.2.3' } };

/** The collapsed trigger as it appears in the nav bar. */
export const Closed: Story = { args: { defaultOpen: false } };

/** No session (auth disabled, telemetry on): only the actions that don't need one. */
export const NoSession: Story = {
  args: { profile: undefined, onReportTrace: () => {} },
};
