// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { PLATFORM_BASE_URL } from '@studio/constants/environment';
import { getVirtualModelHandler } from '@studio/mocks/handlers/virtualModels';
import { server } from '@studio/mocks/node';
import { VirtualModelChatTab } from '@studio/routes/virtualModels/VirtualModelChatTab';
import { fireEvent, render, screen } from '@studio/tests/util/render';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';

const modelChatSpy = vi.fn();

vi.mock('@studio/components/ModelChat', () => ({
  ModelChat: (props: Record<string, unknown>) => {
    modelChatSpy(props);
    return <div data-testid="mock-model-chat" />;
  },
}));

vi.mock('@studio/hooks/useWorkspaceFromPath', () => ({
  useWorkspaceFromPath: () => 'default',
}));

vi.mock('@studio/util/hooks/useRequiredPathParams', () => ({
  useRequiredPathParams: () => ({ virtualModelName: 'support-router' }),
}));

const openParams = async () => {
  const trigger = screen.getByTestId('params-dropdown-trigger');
  fireEvent.pointerDown(trigger, { button: 0 });
  fireEvent.click(trigger);
  await screen.findByTestId('params-dropdown-content');
};

describe('VirtualModelChatTab', () => {
  beforeEach(() => modelChatSpy.mockClear());

  it('chats with the VirtualModel from the URL, without a model picker', () => {
    render(<VirtualModelChatTab />);

    expect(screen.queryByTestId('model-select-v2-trigger')).not.toBeInTheDocument();
    expect(modelChatSpy).toHaveBeenLastCalledWith(
      expect.objectContaining({
        model: 'support-router',
        workspace: 'default',
        promptData: { inference_params: { temperature: 0.7, max_tokens: 4096 } },
      })
    );
  });

  it('offers only the params chat sends, and sends what the user sets', async () => {
    render(<VirtualModelChatTab />);
    await openParams();

    expect(screen.getByText('Temperature')).toBeInTheDocument();
    expect(screen.getByText('Max Tokens')).toBeInTheDocument();
    expect(screen.queryByText('Top P')).not.toBeInTheDocument();

    const [temperature, maxTokens] = screen.getAllByRole('spinbutton');
    expect(maxTokens).toHaveValue(4096);
    fireEvent.change(temperature, { target: { value: '0' } });

    expect(modelChatSpy).toHaveBeenLastCalledWith(
      expect.objectContaining({
        promptData: { inference_params: { temperature: 0, max_tokens: 4096 } },
      })
    );
  });

  it('resets max tokens to the limit this tab starts with', async () => {
    render(<VirtualModelChatTab />);
    await openParams();

    const maxTokens = screen.getByRole('spinbutton', { name: 'Max Tokens value' });
    fireEvent.change(maxTokens, { target: { value: '256' } });
    fireEvent.click(screen.getByRole('button', { name: 'Reset Max Tokens to default value' }));

    expect(modelChatSpy).toHaveBeenLastCalledWith(
      expect.objectContaining({
        promptData: { inference_params: { temperature: 0.7, max_tokens: 4096 } },
      })
    );
  });

  it('keeps sending the last temperature when its box is cleared', async () => {
    render(<VirtualModelChatTab />);
    await openParams();

    const temperature = screen.getByRole('spinbutton', { name: 'Temperature value' });
    fireEvent.change(temperature, { target: { value: '0.4' } });
    fireEvent.change(temperature, { target: { value: '' } });
    fireEvent.blur(temperature);

    expect(temperature).toHaveValue(0.4);
    expect(modelChatSpy).toHaveBeenLastCalledWith(
      expect.objectContaining({
        promptData: { inference_params: { temperature: 0.4, max_tokens: 4096 } },
      })
    );
  });

  it("offers the default model's reasoning controls and sends the picked one", async () => {
    server.use(
      getVirtualModelHandler({ default_model_entity: 'nvidia/llama-70b' }),
      http.get(`${PLATFORM_BASE_URL}/apis/models/v2/workspaces/nvidia/models/llama-70b`, () =>
        HttpResponse.json({
          workspace: 'nvidia',
          name: 'llama-70b',
          metadata: { reasoning: { effort_levels: ['low', 'high'] } },
        })
      )
    );
    render(<VirtualModelChatTab />);
    await openParams();

    await userEvent.click(await screen.findByRole('combobox', { name: /Reasoning/ }));
    await userEvent.click(await screen.findByRole('option', { name: 'high' }));

    expect(modelChatSpy).toHaveBeenLastCalledWith(
      expect.objectContaining({ reasoning: { effort: 'high' } })
    );
  });

  it('offers only the reasoning efforts every model the VirtualModel routes to accepts', async () => {
    const efforts: Record<string, string[]> = {
      'llama-70b': ['low', 'medium', 'high'],
      nano: ['low', 'high'],
    };
    server.use(
      getVirtualModelHandler({
        default_model_entity: 'nvidia/llama-70b',
        models: [{ model: 'nvidia/nano' }],
      }),
      http.get(`${PLATFORM_BASE_URL}/apis/models/v2/workspaces/nvidia/models/:name`, ({ params }) =>
        HttpResponse.json({
          workspace: 'nvidia',
          name: params.name,
          metadata: { reasoning: { effort_levels: efforts[params.name as string] } },
        })
      )
    );
    render(<VirtualModelChatTab />);
    await openParams();

    await userEvent.click(await screen.findByRole('combobox', { name: /Reasoning/ }));

    expect(await screen.findByRole('option', { name: 'high' })).toBeInTheDocument();
    expect(screen.queryByRole('option', { name: 'medium' })).not.toBeInTheDocument();
  });
});
