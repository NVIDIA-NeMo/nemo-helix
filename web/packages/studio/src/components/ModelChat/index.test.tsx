// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getEntityReference } from '@nemo/common/src/namedEntity';
import { ModelChat } from '@studio/components/ModelChat';
import { entityStoreBaseModel1 } from '@studio/mocks/entity-store/models';
import { render, renderRoute, screen, waitFor, within } from '@studio/tests/util/render';

vi.mock('@nemo/common/src/hooks/useChatCompletion', () => ({
  useChatCompletion: () => ({
    mutateAsync: vi.fn(),
  }),
}));

describe('ModelChat', () => {
  const modelName = getEntityReference(entityStoreBaseModel1);

  it('shows the model name in the composer placeholder', async () => {
    render(<ModelChat model={modelName} />);

    expect(await screen.findByPlaceholderText(`Message ${modelName}`)).toBeInTheDocument();
  });

  it('renders provided initialMessages in the thread', async () => {
    render(
      <ModelChat
        model={modelName}
        initialMessages={[
          { role: 'user', content: 'Tell me a story' },
          { role: 'assistant', content: 'Once upon a time...' },
        ]}
      />
    );

    expect(await screen.findByText('Tell me a story')).toBeInTheDocument();
    expect(await screen.findByText('Once upon a time...')).toBeInTheDocument();
  });

  it('renders tool calls as collapsed work steps', async () => {
    render(
      <ModelChat
        model={modelName}
        initialMessages={[
          { role: 'user', content: 'Weather in Paris?' },
          {
            role: 'assistant',
            content: [
              {
                type: 'tool-call',
                toolCallId: 'call_weather',
                toolName: 'get_weather',
                args: { city: 'Paris' },
              },
              { type: 'text', text: 'Light rain.' },
            ],
            status: { type: 'complete', reason: 'stop' },
          },
        ]}
      />
    );

    expect(await screen.findByText('Light rain.')).toBeInTheDocument();
    const group = screen.getByTestId('assistant-work-group');
    expect(group).not.toHaveAttribute('open');
    expect(within(group).getByTestId('assistant-work-group-label')).toHaveTextContent(
      'Ran 1 tool call'
    );
    const step = within(group).getByTestId('assistant-work-tool-call');
    expect(step).toHaveTextContent('Used get_weather');
    expect(within(step).getByText('Arguments')).toBeInTheDocument();
    await waitFor(() =>
      expect(within(group).getByTestId('nv-code-snippet-code')).not.toHaveClass(
        'nv-code-snippet-code--loading'
      )
    );
  });

  it('disables the composer when modelChatStatus is not enabled', async () => {
    render(<ModelChat model={modelName} modelChatStatus="pending" />);

    expect(await screen.findByRole('textbox', { name: /Task prompt/i })).toBeDisabled();
    expect(await screen.findByText('Model Deployment in Progress')).toBeInTheDocument();
  });

  it('offers a deploy CTA when the chat is disabled and a model ref is given', async () => {
    renderRoute(
      <ModelChat model={modelName} modelChatStatus="disabled" deployModelRef="default/my-model" />
    );

    expect(await screen.findByText('Chat Unavailable')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Deploy this model' })).toBeInTheDocument();
  });

  it('shows the unavailable reason instead of the deploy CTA', async () => {
    renderRoute(
      <ModelChat
        model={modelName}
        modelChatStatus="disabled"
        unavailableReason="Provider default/build is ERROR: 401 Unauthorized"
        deployModelRef="default/my-model"
      />
    );

    expect(
      await screen.findByText('Provider default/build is ERROR: 401 Unauthorized')
    ).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /^Deploy/ })).not.toBeInTheDocument();
  });

  it('keeps showing the unavailable reason once the thread has messages', async () => {
    render(
      <ModelChat
        model={modelName}
        modelChatStatus="disabled"
        unavailableReason="Provider default/build is ERROR: 401 Unauthorized"
        initialMessages={[
          { role: 'user', content: 'Tell me a story' },
          { role: 'assistant', content: 'Once upon a time...' },
        ]}
      />
    );

    expect(await screen.findByText('Once upon a time...')).toBeInTheDocument();
    expect(
      await screen.findByText('Provider default/build is ERROR: 401 Unauthorized')
    ).toBeInTheDocument();
    expect(screen.getByRole('textbox', { name: /Task prompt/i })).toBeDisabled();
  });

  it('omits the deploy CTA when no model ref is given', async () => {
    renderRoute(<ModelChat model={modelName} modelChatStatus="disabled" />);

    expect(await screen.findByText('Chat Unavailable')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /^Deploy/ })).not.toBeInTheDocument();
  });

  it('uses the caller-supplied label (adapter chats deploy the base model)', async () => {
    renderRoute(
      <ModelChat
        model={modelName}
        modelChatStatus="disabled"
        deployModelRef="default/base-model"
        deployModelLabel="Deploy base model"
      />
    );

    expect(await screen.findByRole('button', { name: 'Deploy base model' })).toBeInTheDocument();
  });

  it('does not offer the CTA while a deployment is pending', async () => {
    renderRoute(
      <ModelChat model={modelName} modelChatStatus="pending" deployModelRef="default/my-model" />
    );

    expect(await screen.findByText('Model Deployment in Progress')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /^Deploy/ })).not.toBeInTheDocument();
  });
});
