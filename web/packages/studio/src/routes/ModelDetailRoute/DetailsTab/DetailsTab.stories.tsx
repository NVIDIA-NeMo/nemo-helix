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
import type { CustomizationJob } from '@studio/util/customizationBackend';
import { Route, Routes } from 'react-router';

/**
 * Layout review for the model Details tab. Nothing here is served, so the chat shows its
 * unavailable state and the Code tab warns that the snippet would fail.
 */
const meta: Meta<typeof DetailsTab> = {
  component: DetailsTab,
  title: 'Routes/ModelDetail/DetailsTab',
  parameters: { layout: 'fullscreen' },
  decorators: [
    (Story) => {
      // The tab reads the model from the URL, as it does on the real route. The wrapper is the
      // scrolling size container the route provides.
      const page = (
        <div className="h-[calc(100vh-2rem)] overflow-y-auto p-6 [container-type:size]">
          <Story />
        </div>
      );
      return (
        <TooltipProvider>
          <ToastProvider>
            <Routes>
              <Route path={ROUTES.workspace.modelDetail} element={page} />
              <Route path={ROUTES.workspace.modelAdapterDetail} element={page} />
            </Routes>
          </ToastProvider>
        </TooltipProvider>
      );
    },
  ],
};

export default meta;

type Story = StoryObj<typeof DetailsTab>;

const NO_JOB: ModelLineage['job'] = { jobName: undefined, workspace: 'default', isLoading: false };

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

const JOB_RECORD = {
  status: 'completed',
  created_at: '2026-11-20T14:02:11Z',
} as CustomizationJob;

export const BaseModel: Story = {
  parameters: {
    router: { initialPath: '/workspaces/default/fine-tune/models/nemotron-super-49b-instruct' },
  },
  args: {
    model: modelDetailBase,
    adapter: null,
    lineage: lineage({ job: NO_JOB, fileset: null }),
  },
};

export const FineTune: Story = {
  parameters: {
    router: { initialPath: '/workspaces/default/fine-tune/models/support-desk-nemotron-sft' },
  },
  args: { model: modelDetailFineTune, adapter: null, lineage: lineage(), jobRecord: JOB_RECORD },
};

export const Adapter: Story = {
  parameters: {
    router: {
      initialPath: `/workspaces/default/fine-tune/models/nemotron-super-49b-instruct/adapters/${modelDetailAdapter.name}`,
    },
  },
  args: {
    model: modelDetailBase,
    adapter: modelDetailAdapter,
    lineage: lineage({ deployment: { kind: 'adapter-not-loaded' } }),
    jobRecord: JOB_RECORD,
  },
};

export const Sparse: Story = {
  parameters: { router: { initialPath: '/workspaces/default/fine-tune/models/minimal-model' } },
  args: {
    model: modelDetailSparse,
    adapter: null,
    lineage: lineage({ job: NO_JOB, fileset: null }),
  },
};
