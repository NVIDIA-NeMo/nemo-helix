// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { Meta, StoryObj } from '@storybook/react';
import { UnauthorizedWorkspace } from '@studio/components/Layouts/UnauthorizedWorkspace';

const meta: Meta<typeof UnauthorizedWorkspace> = {
  component: UnauthorizedWorkspace,
  title: 'Studio/Layouts/UnauthorizedWorkspace',
  parameters: { layout: 'fullscreen' },
  // The screen centers itself in its parent's height, as it does in the page's content area.
  decorators: [
    (Story) => (
      <div className="h-screen bg-surface-sunken">
        <Story />
      </div>
    ),
  ],
};

export default meta;

type Story = StoryObj<typeof UnauthorizedWorkspace>;

/**
 * Rendered by WorkspaceGuard when the workspace access check returns 403. The error is
 * terminal for this workspace, so the one action takes the user to their own dashboard.
 */
export const Default: Story = {};
