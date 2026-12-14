// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { Meta, StoryObj } from '@storybook/react';
import { AuthPending } from '@studio/components/Layouts/AuthPending';

const meta: Meta<typeof AuthPending> = {
  component: AuthPending,
  title: 'Studio/Layouts/Auth/AuthPending',
  parameters: { layout: 'fullscreen' },
};

export default meta;
type Story = StoryObj<typeof AuthPending>;

/**
 * Whole-view wait while the sign-in status is checked. A full-page spinner is the documented
 * exception for auth screens: nothing else can render until the answer arrives.
 */
export const Default: Story = {};
