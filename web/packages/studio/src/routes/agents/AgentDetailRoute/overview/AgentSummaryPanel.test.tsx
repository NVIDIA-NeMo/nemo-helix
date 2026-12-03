// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useModelsListProviders } from '@nemo/sdk/generated/platform/model-providers';
import { AgentSummaryPanel } from '@studio/routes/agents/AgentDetailRoute/overview/AgentSummaryPanel';
import { render, screen } from '@studio/tests/util/render';

vi.mock('@nemo/sdk/generated/platform/model-providers', () => ({
  useModelsListProviders: vi.fn(),
}));

const existingModels = new Set(['ws/nvidia-nemotron-nano']);

vi.mock('@nemo/sdk/generated/platform/models', () => ({
  getModelsGetModelQueryOptions: (
    workspace: string,
    name: string,
    _params: unknown,
    options?: { query?: object }
  ) => ({
    queryKey: ['model', workspace, name],
    queryFn: () =>
      existingModels.has(`${workspace}/${name}`)
        ? Promise.resolve({ workspace, name })
        : Promise.reject(new Error('Not found')),
    ...options?.query,
  }),
}));

const mockedListProviders = vi.mocked(useModelsListProviders);

describe('AgentSummaryPanel', () => {
  beforeEach(() => {
    mockedListProviders.mockImplementation(
      (workspace) =>
        ({
          data:
            workspace === 'default'
              ? {
                  data: [
                    {
                      served_models: [
                        {
                          served_model_name: 'nvidia/nemotron-3-ultra-550b-a55b',
                          model_entity_id: 'default/nvidia-nemotron-3-ultra-550b-a55b',
                        },
                      ],
                    },
                  ],
                }
              : { data: [] },
        }) as unknown as ReturnType<typeof useModelsListProviders>
    );
  });

  it('links a bare model name to its catalog page', async () => {
    render(<AgentSummaryPanel workspace="ws" modelNames={['nvidia-nemotron-nano']} />);

    expect(await screen.findByRole('link', { name: 'nvidia-nemotron-nano' })).toHaveAttribute(
      'href',
      '/workspaces/ws/base-models/nvidia-nemotron-nano'
    );
  });

  it('links a provider model id to the model that serves it', async () => {
    render(<AgentSummaryPanel workspace="ws" modelNames={['nvidia/nemotron-3-ultra-550b-a55b']} />);

    expect(
      await screen.findByRole('link', { name: 'nvidia/nemotron-3-ultra-550b-a55b' })
    ).toHaveAttribute('href', '/workspaces/ws/base-models/nvidia-nemotron-3-ultra-550b-a55b');
  });

  it('shows a served model as plain text while its model lookup is pending', () => {
    render(<AgentSummaryPanel workspace="ws" modelNames={['nvidia/nemotron-3-ultra-550b-a55b']} />);

    expect(screen.getByText('nvidia/nemotron-3-ultra-550b-a55b')).toBeInTheDocument();
    expect(screen.queryByRole('link')).not.toBeInTheDocument();
  });

  it('shows a served model as plain text while workspace providers are loading', () => {
    mockedListProviders.mockImplementation(
      (workspace) =>
        (workspace === 'default'
          ? {
              data: {
                data: [
                  {
                    served_models: [
                      {
                        served_model_name: 'acme/team/gpt-4o',
                        model_entity_id: 'default/gpt-4o',
                      },
                    ],
                  },
                ],
              },
              isPending: false,
            }
          : { data: undefined, isPending: true }) as unknown as ReturnType<
          typeof useModelsListProviders
        >
    );
    render(<AgentSummaryPanel workspace="ws" modelNames={['acme/team/gpt-4o']} />);

    expect(screen.getByText('acme/team/gpt-4o')).toBeInTheDocument();
    expect(screen.queryByRole('link')).not.toBeInTheDocument();
  });

  it('shows a bare model name with no model entity as plain text', async () => {
    render(<AgentSummaryPanel workspace="ws" modelNames={['gpt-4o']} />);

    expect(await screen.findByText('gpt-4o')).toBeInTheDocument();
    expect(screen.queryByRole('link')).not.toBeInTheDocument();
  });

  it('shows a provider model id that no provider serves as plain text', () => {
    render(<AgentSummaryPanel workspace="ws" modelNames={['openai/gpt-5']} />);

    expect(screen.getByText('openai/gpt-5')).toBeInTheDocument();
    expect(screen.queryByRole('link')).not.toBeInTheDocument();
  });
});
