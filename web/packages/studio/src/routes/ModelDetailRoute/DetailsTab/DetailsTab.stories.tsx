// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ToastProvider } from '@nemo/common/src/providers/toast/ToastProvider';
import { TooltipProvider } from '@nvidia/foundations-react-core';
import type { Meta, StoryObj } from '@storybook/react';
import { ROUTES } from '@studio/constants/routes';
import type { ModelLineage } from '@studio/hooks/useModelLineage';
import {
  modelDetailAdapter,
  modelDetailBase,
  modelDetailFineTune,
  modelDetailSparse,
} from '@studio/mocks/entity-store/modelDetailFixtures';
import { DetailsTab } from '@studio/routes/ModelDetailRoute/DetailsTab';
import { Route, Routes } from 'react-router';

/**
 * Layout review for the Model details tab. Nothing here is served, so the chat shows its
 * "not available" state and the Code tab shows the not-deployed note.
 */
const meta: Meta<typeof DetailsTab> = {
  component: DetailsTab,
  title: 'Routes/ModelDetail/DetailsTab',
  parameters: { layout: 'fullscreen' },
  decorators: [
    (Story) => (
      <TooltipProvider>
        <ToastProvider>
          {/* The tab reads the workspace and model from the URL, as it does on the real route. */}
          <Routes>
            <Route
              path={ROUTES.workspace.modelDetail}
              element={
                <div className="h-[calc(100vh-2rem)] p-6">
                  <Story />
                </div>
              }
            />
          </Routes>
        </ToastProvider>
      </TooltipProvider>
    ),
  ],
};

export default meta;

type Story = StoryObj<typeof DetailsTab>;

const lineage = (overrides: Partial<ModelLineage> = {}): ModelLineage => ({
  model: undefined,
  adapter: null,
  isLoading: false,
  isError: false,
  isAdapterMissing: false,
  job: { jobName: 'sft-support-desk-7f3a', workspace: 'default', isLoading: false },
  fileset: { workspace: 'default', name: 'support-desk-nemotron-sft' },
  deployment: { kind: 'not-deployed' },
  baseDeployment: { kind: 'not-deployed' },
  ...overrides,
});

const JOB = {
  status: 'completed',
  created_at: '2026-11-20T14:02:11Z',
} as unknown as NonNullable<React.ComponentProps<typeof DetailsTab>['jobRecord']>;

export const BaseModel: Story = {
  parameters: {
    router: { initialPath: '/workspaces/default/fine-tune/models/nemotron-super-49b-instruct' },
  },
  args: {
    model: modelDetailBase,
    adapter: null,
    lineage: lineage({
      job: { jobName: undefined, workspace: 'default', isLoading: false },
      fileset: null,
    }),
  },
};

export const FineTune: Story = {
  parameters: {
    router: { initialPath: '/workspaces/default/fine-tune/models/support-desk-nemotron-sft' },
  },
  args: { model: modelDetailFineTune, adapter: null, lineage: lineage(), jobRecord: JOB },
};

export const Adapter: Story = {
  parameters: {
    router: { initialPath: '/workspaces/default/fine-tune/models/nemotron-super-49b-instruct' },
  },
  args: {
    model: modelDetailBase,
    adapter: modelDetailAdapter,
    lineage: lineage({ deployment: { kind: 'adapter-not-loaded' } }),
    jobRecord: JOB,
  },
};

export const Sparse: Story = {
  parameters: { router: { initialPath: '/workspaces/default/fine-tune/models/minimal-model' } },
  args: {
    model: modelDetailSparse,
    adapter: null,
    lineage: lineage({
      job: { jobName: undefined, workspace: 'default', isLoading: false },
      fileset: null,
    }),
  },
};
