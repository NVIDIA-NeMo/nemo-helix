// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ToastProvider } from '@nemo/common/src/providers/toast/ToastProvider';
import type { Meta, StoryObj } from '@storybook/react';
import { AuthError } from '@studio/components/Layouts/AuthError';

const meta = {
  component: AuthError,
  title: 'Studio/Layouts/Auth/AuthError',
  parameters: { layout: 'fullscreen' },
  args: { canSignIn: true, canSignOut: true, onSignIn: () => {} },
  // Sign out reports failures through a toast, so the hook needs a provider.
  decorators: [
    (Story) => (
      <ToastProvider>
        <Story />
      </ToastProvider>
    ),
  ],
} satisfies Meta<typeof AuthError>;

export default meta;
type Story = StoryObj<typeof meta>;

/** The session check failed, and Studio knows both a sign-in and a sign-out flow. */
export const CanSignInAndOut: Story = {};

/** Sign-in only: the copy still points at signing in again. */
export const CanSignInOnly: Story = { args: { canSignOut: false } };

/** Studio could not determine a flow, so Refresh is the only action and the copy drops sign-in. */
export const RefreshOnly: Story = { args: { canSignIn: false, canSignOut: false } };
