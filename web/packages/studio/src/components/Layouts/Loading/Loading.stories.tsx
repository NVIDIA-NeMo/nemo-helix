// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { Meta, StoryObj } from '@storybook/react';
import { Loading } from '@studio/components/Layouts/Loading';

const meta = {
  component: Loading,
  title: 'Studio/Layouts/Loading',
  parameters: { layout: 'fullscreen' },
  decorators: [
    (Story) => (
      <div className="h-screen bg-surface-sunken">
        <Story />
      </div>
    ),
  ],
} satisfies Meta<typeof Loading>;

export default meta;
type Story = StoryObj<typeof meta>;

/** A panel-sized wait. */
export const Default: Story = {};

/**
 * What `/auth/success` renders while it finishes the OIDC redirect and sets up the personal
 * workspace. The same spinner, with a message that says what is actually happening.
 */
export const AuthCallback: Story = { args: { description: 'Completing sign-in...' } };
