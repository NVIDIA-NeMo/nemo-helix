// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getAgentsGetAgentQueryKey } from '@nemo/sdk/generated/agents/agents';
import type { Agent } from '@nemo/sdk/generated/agents/schema/Agent';
import { useModelsListProviders } from '@nemo/sdk/generated/platform/model-providers';
import { AgentSummaryPanel } from '@studio/routes/agents/AgentDetailRoute/overview/AgentSummaryPanel';
import { act, render, screen, waitFor } from '@studio/tests/util/render';
import { useQuery } from '@tanstack/react-query';
import userEvent from '@testing-library/user-event';
import { useState } from 'react';

const updateAgent = vi.hoisted(() => vi.fn());

vi.mock('@nemo/sdk/generated/agents/agents', async (importOriginal) => {
  const { useMutation } = await import('@tanstack/react-query');
  return {
    ...(await importOriginal<object>()),
    useAgentsUpdateAgent: ({ mutation }: { mutation: object }) =>
      useMutation({ ...mutation, mutationFn: updateAgent }),
  };
});

vi.mock('@nemo/common/src/components/ModelSelectV2/WorkspaceModelSelect', () => ({
  WorkspaceModelSelect: ({
    onValueChange,
    disabled,
  }: {
    onValueChange: (selection: { model: string }) => void;
    disabled?: boolean;
  }) => (
    <button disabled={disabled} onClick={() => onValueChange({ model: 'default/new' })}>
      Pick new model
    </button>
  ),
}));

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

  it('hides the prefix only for a model in the same workspace', () => {
    render(<AgentSummaryPanel workspace="ws" modelNames={['ws/local', 'default/shared']} />);

    expect(screen.getByText('local')).toBeInTheDocument();
    expect(screen.getByText('default/shared')).toBeInTheDocument();
  });

  it('shows a provider model id that no provider serves as plain text', () => {
    render(<AgentSummaryPanel workspace="ws" modelNames={['openai/gpt-5']} />);

    expect(screen.getByText('openai/gpt-5')).toBeInTheDocument();
    expect(screen.queryByRole('link')).not.toBeInTheDocument();
  });

  describe('editing', () => {
    const agent = {
      id: 'agent-1',
      name: 'calc',
      workspace: 'ws',
      description: 'Old description',
      config: { models: { default: { provider: 'openai', model: 'gpt-4o' } } },
    } as unknown as Agent;

    const savedAgent = { ...agent, description: 'New description' };
    const getAgent = vi.fn();

    const QueriedPanel = () => {
      const { data, refetch } = useQuery<Agent>({
        queryKey: getAgentsGetAgentQueryKey('ws', 'calc'),
        queryFn: getAgent,
      });
      return (
        <>
          <button onClick={() => void refetch()}>Refetch</button>
          <AgentSummaryPanel workspace="ws" agent={data} modelNames={['gpt-4o']} />
        </>
      );
    };

    beforeEach(() => {
      updateAgent.mockReset().mockResolvedValue(savedAgent);
      getAgent.mockReset().mockResolvedValue(agent);
    });

    it('saves and shows a new description', async () => {
      const user = userEvent.setup();
      render(<QueriedPanel />);

      await user.click(await screen.findByRole('button', { name: 'Edit description' }));
      expect(screen.getByRole('button', { name: 'Save' })).toBeDisabled();
      const input = screen.getByRole('textbox', { name: 'Description' });
      await user.clear(input);
      await user.type(input, 'New description');
      await user.click(screen.getByRole('button', { name: 'Save' }));

      await waitFor(() =>
        expect(updateAgent.mock.calls[0]?.[0]).toEqual({
          workspace: 'ws',
          name: 'calc',
          data: { description: 'New description' },
        })
      );
      expect(await screen.findByRole('button', { name: 'Edit description' })).toBeInTheDocument();
      expect(screen.getByText('New description')).toBeInTheDocument();
    });

    it('keeps the saved description when an older fetch finishes late', async () => {
      const user = userEvent.setup();
      render(<QueriedPanel />);

      await user.click(await screen.findByRole('button', { name: 'Edit description' }));
      let finishFetch: (agent: Agent) => void = () => {};
      getAgent.mockReturnValue(new Promise<Agent>((resolve) => (finishFetch = resolve)));
      await user.click(screen.getByRole('button', { name: 'Refetch' }));
      await user.type(screen.getByRole('textbox', { name: 'Description' }), '!');
      await user.click(screen.getByRole('button', { name: 'Save' }));
      expect(await screen.findByText('New description')).toBeInTheDocument();

      await act(async () => {
        finishFetch(agent);
        await new Promise((resolve) => setTimeout(resolve, 20));
      });

      expect(screen.getByText('New description')).toBeInTheDocument();
    });

    it('saves a new model as a config patch', async () => {
      const user = userEvent.setup();
      render(<AgentSummaryPanel workspace="ws" agent={agent} modelNames={['gpt-4o']} />);

      await user.click(screen.getByRole('button', { name: 'Edit model' }));
      await user.click(screen.getByRole('button', { name: 'Pick new model' }));
      await user.click(screen.getByRole('button', { name: 'Save' }));

      await waitFor(() =>
        expect(updateAgent.mock.calls[0]?.[0]).toEqual({
          workspace: 'ws',
          name: 'calc',
          data: { config: { models: { default: { model: 'default/new' } } } },
        })
      );
    });

    it('saves a model from the same workspace without the workspace prefix', async () => {
      const user = userEvent.setup();
      render(<AgentSummaryPanel workspace="default" agent={agent} modelNames={['gpt-4o']} />);

      await user.click(screen.getByRole('button', { name: 'Edit model' }));
      await user.click(screen.getByRole('button', { name: 'Pick new model' }));
      await user.click(screen.getByRole('button', { name: 'Save' }));

      await waitFor(() =>
        expect(updateAgent.mock.calls[0]?.[0].data).toEqual({
          config: { models: { default: { model: 'new' } } },
        })
      );
    });

    it('keeps the draft open when saving fails', async () => {
      updateAgent.mockRejectedValue(new Error('nope'));
      const user = userEvent.setup();
      render(<AgentSummaryPanel workspace="ws" agent={agent} modelNames={['gpt-4o']} />);

      await user.click(screen.getByRole('button', { name: 'Edit description' }));
      await user.type(screen.getByRole('textbox', { name: 'Description' }), '!');
      await user.click(screen.getByRole('button', { name: 'Save' }));

      await waitFor(() => expect(updateAgent).toHaveBeenCalled());
      await waitFor(() => expect(screen.getByRole('button', { name: 'Save' })).toBeEnabled());
      expect(screen.getByRole('textbox', { name: 'Description' })).toHaveValue('Old description!');
    });

    it('locks the draft while saving', async () => {
      updateAgent.mockReturnValue(new Promise(() => {}));
      const user = userEvent.setup();
      render(<AgentSummaryPanel workspace="ws" agent={agent} modelNames={['gpt-4o']} />);

      await user.click(screen.getByRole('button', { name: 'Edit description' }));
      const input = screen.getByRole('textbox', { name: 'Description' });
      await user.type(input, '!');
      await user.click(screen.getByRole('button', { name: 'Save' }));

      await waitFor(() => expect(input).toBeDisabled());
    });

    it('locks the model picker while saving', async () => {
      updateAgent.mockReturnValue(new Promise(() => {}));
      const user = userEvent.setup();
      render(<AgentSummaryPanel workspace="ws" agent={agent} modelNames={['gpt-4o']} />);

      await user.click(screen.getByRole('button', { name: 'Edit model' }));
      const picker = screen.getByRole('button', { name: 'Pick new model' });
      await user.click(picker);
      await user.click(screen.getByRole('button', { name: 'Save' }));

      await waitFor(() => expect(picker).toBeDisabled());
    });

    it('drops the draft when switching to another agent', async () => {
      const user = userEvent.setup();
      const Switcher = () => {
        const [current, setCurrent] = useState(agent);
        return (
          <>
            <button
              onClick={() =>
                setCurrent({ ...agent, name: 'other', description: 'Other description' })
              }
            >
              Switch agent
            </button>
            <AgentSummaryPanel workspace="ws" agent={current} modelNames={['gpt-4o']} />
          </>
        );
      };
      render(<Switcher />);

      await user.click(screen.getByRole('button', { name: 'Edit description' }));
      await user.type(screen.getByRole('textbox', { name: 'Description' }), '!');
      await user.click(screen.getByRole('button', { name: 'Switch agent' }));

      expect(screen.queryByRole('textbox', { name: 'Description' })).not.toBeInTheDocument();
      expect(screen.getByText('Other description')).toBeInTheDocument();
    });

    it('does not offer model edits for a plugin-managed agent', () => {
      render(
        <AgentSummaryPanel
          workspace="ws"
          agent={{ ...agent, plugin_managed_agent: { type: 'compass.analyst' } }}
          modelNames={['gpt-4o']}
        />
      );

      expect(screen.queryByRole('button', { name: 'Edit model' })).not.toBeInTheDocument();
      expect(screen.getByRole('button', { name: 'Edit description' })).toBeInTheDocument();
    });
  });
});
