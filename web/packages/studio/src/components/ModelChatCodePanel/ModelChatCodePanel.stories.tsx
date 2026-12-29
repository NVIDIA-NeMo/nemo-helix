// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { Adapter, ModelEntity, ModelProvider } from '@nemo/sdk/generated/platform/schema';
import { ModelProviderStatus } from '@nemo/sdk/generated/platform/schema/ModelProviderStatus';
import { TooltipProvider } from '@nvidia/foundations-react-core';
import type { Meta, StoryObj } from '@storybook/react';
import { ModelChatCodePanel } from '@studio/components/ModelChatCodePanel';
import { http, HttpResponse } from 'msw';

const CREATED_AT = '2026-01-01T00:00:00Z';
const PROVIDER_API = '/apis/models/v2/workspaces/:workspace/providers/:provider';

/** Served by a provider, with a saved prompt the chat starts from. */
const endpointModel: ModelEntity = {
  name: 'llama-3.1-8b-instruct',
  workspace: 'default',
  created_at: CREATED_AT,
  updated_at: CREATED_AT,
  model_providers: ['default/build'],
  api_endpoint: {
    url: 'https://integrate.api.nvidia.com/v1',
    model_id: 'meta/llama-3.1-8b-instruct',
  },
  prompt: {
    system_prompt: 'You are a concise assistant.',
    inference_params: { temperature: 0.2, max_tokens: 512, top_p: 0.9, stop: ['</answer>'] },
  },
} as ModelEntity;

/** Nothing serves it, so the chat offers to deploy it. */
const undeployedModel: ModelEntity = {
  name: 'nemotron-nano-9b',
  workspace: 'default',
  created_at: CREATED_AT,
  updated_at: CREATED_AT,
} as ModelEntity;

const adapter: Adapter = {
  name: 'support-lora',
  workspace: 'default',
  finetuning_type: 'lora',
  created_at: CREATED_AT,
} as Adapter;

/**
 * Chat with a model entity, or copy the same request as CLI, Python or cURL. The Parameters
 * button opens the system prompt and sampling settings, which apply to both tabs.
 */
const meta: Meta<typeof ModelChatCodePanel> = {
  component: ModelChatCodePanel,
  title: 'Components/ModelChatCodePanel',
  parameters: { layout: 'fullscreen' },
  decorators: [
    (Story) => (
      <TooltipProvider>
        <div className="h-[calc(100vh-2rem)] p-6">
          <div className="h-full overflow-hidden rounded-lg border border-base">
            <Story />
          </div>
        </div>
      </TooltipProvider>
    ),
  ],
};

export default meta;

type Story = StoryObj<typeof ModelChatCodePanel>;

/** A provider lists the model among its served models, so the chat is live. */
export const Ready: Story = {
  args: { model: endpointModel, adapter: null },
  parameters: {
    msw: {
      handlers: [
        http.get<never, never, ModelProvider>(PROVIDER_API, () =>
          HttpResponse.json({
            name: 'build',
            workspace: 'default',
            host_url: 'https://integrate.api.nvidia.com',
            status: ModelProviderStatus.READY,
            served_models: [
              {
                model_entity_id: 'default/llama-3.1-8b-instruct',
                served_model_name: 'meta/llama-3.1-8b-instruct',
              },
            ],
          } as ModelProvider)
        ),
      ],
    },
  },
};

export const NotDeployed: Story = { args: { model: undeployedModel, adapter: null } };

/** An adapter is served on its base model's deployment, so it waits for one too. */
export const WithAdapter: Story = {
  args: { model: { ...undeployedModel, adapters: [adapter] }, adapter },
};
