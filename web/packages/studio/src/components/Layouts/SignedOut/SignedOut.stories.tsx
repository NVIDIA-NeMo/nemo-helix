// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { Meta, StoryObj } from '@storybook/react';
import { SignedOut } from '@studio/components/Layouts/SignedOut';

const meta = {
  component: SignedOut,
  title: 'Studio/Layouts/Auth/SignedOut',
  parameters: { layout: 'fullscreen' },
  args: { onSignIn: () => {} },
} satisfies Meta<typeof SignedOut>;

export default meta;
type Story = StoryObj<typeof meta>;

/**
 * Shown after an explicit sign-out or when the ID token has expired. A single primary action:
 * signing in again is the only way forward, so there is no retry.
 */
export const Default: Story = {};
