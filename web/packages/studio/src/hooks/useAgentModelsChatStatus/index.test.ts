// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { AgentConfig } from '@nemo/common/src/utils/agents';
import { modelsGetProvider } from '@nemo/sdk/generated/platform/model-providers';
import { modelsGetModel } from '@nemo/sdk/generated/platform/models';
import type { ModelEntity, ModelProvider, VirtualModel } from '@nemo/sdk/generated/platform/schema';
import { ModelProviderStatus } from '@nemo/sdk/generated/platform/schema/ModelProviderStatus';
import { getVirtualModel } from '@nemo/sdk/generated/platform/virtual-models';
import { useAgentModelsChatStatus } from '@studio/hooks/useAgentModelsChatStatus';
import { wrapper } from '@studio/tests/util/TestQueryClient';
import { act, renderHook, waitFor } from '@testing-library/react';

vi.mock('@nemo/sdk/generated/platform/virtual-models', async (importOriginal) => ({
  ...(await importOriginal<object>()),
  getVirtualModel: vi.fn(),
}));
vi.mock('@nemo/sdk/generated/platform/models', async (importOriginal) => ({
  ...(await importOriginal<object>()),
  modelsGetModel: vi.fn(),
}));
vi.mock('@nemo/sdk/generated/platform/model-providers', async (importOriginal) => ({
  ...(await importOriginal<object>()),
  modelsGetProvider: vi.fn(),
}));

const config: AgentConfig = {
  models: {
    default: {
      model: 'llama',
      base_url: 'http://localhost:8080/apis/inference-gateway/v2/workspaces/default/openai/-/v1',
    },
  },
};

const virtualModel = (overrides: Partial<VirtualModel> = {}) =>
  ({
    workspace: 'default',
    name: 'llama',
    default_model_entity: 'default/llama',
    ...overrides,
  }) as VirtualModel;

const provider = (status: ModelProviderStatus, status_message?: string) =>
  ({
    workspace: 'default',
    name: 'build',
    status,
    status_message,
    served_models: [{ model_entity_id: 'default/llama' }],
  }) as ModelProvider;

const render = () => renderHook(() => useAgentModelsChatStatus(config), { wrapper });

describe('useAgentModelsChatStatus', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(getVirtualModel).mockResolvedValue(virtualModel());
    vi.mocked(modelsGetModel).mockResolvedValue({
      workspace: 'default',
      name: 'llama',
      model_providers: ['default/build'],
    } as ModelEntity);
    vi.mocked(modelsGetProvider).mockResolvedValue(provider(ModelProviderStatus.READY));
  });

  it('is enabled when the provider serving each model is READY', async () => {
    const { result } = render();

    await waitFor(() => expect(modelsGetProvider).toHaveBeenCalledWith('default', 'build'));
    expect(result.current).toEqual({ status: 'enabled' });
  });

  it('also checks models passed alongside the config', async () => {
    vi.mocked(getVirtualModel).mockImplementation(async (_workspace, name) => {
      if (name === 'gone') {
        throw { response: { status: 404 } };
      }
      return virtualModel();
    });

    const { result } = renderHook(() => useAgentModelsChatStatus(undefined, ['default/gone']), {
      wrapper,
    });

    await waitFor(() =>
      expect(result.current).toEqual({
        status: 'disabled',
        reason: 'Model default/gone does not exist.',
      })
    );
  });

  it('disables chat with the reason of a failing provider', async () => {
    vi.mocked(modelsGetProvider).mockResolvedValue(
      provider(ModelProviderStatus.ERROR, '401 Unauthorized')
    );

    const { result } = render();

    await waitFor(() =>
      expect(result.current).toEqual({
        status: 'disabled',
        reason: 'Provider default/build is ERROR: 401 Unauthorized',
      })
    );
  });

  it('disables chat for a failing provider that omits the model from served_models', async () => {
    vi.mocked(modelsGetProvider).mockResolvedValue({
      ...provider(ModelProviderStatus.ERROR, '401 Unauthorized'),
      served_models: [],
    });

    const { result } = render();

    await waitFor(() => expect(result.current.status).toBe('disabled'));
  });

  it('keeps polling a failing provider that omits the model so it can recover', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.mocked(modelsGetProvider).mockResolvedValueOnce({
      ...provider(ModelProviderStatus.ERROR, 'down'),
      served_models: [],
    });

    const { result } = render();
    await waitFor(() => expect(result.current.status).toBe('disabled'));
    vi.mocked(modelsGetProvider).mockResolvedValue({
      ...provider(ModelProviderStatus.READY),
      served_models: [],
    });
    await act(() => vi.advanceTimersByTimeAsync(15_000));

    await waitFor(() => expect(result.current).toEqual({ status: 'enabled' }));
    vi.useRealTimers();
  });

  it('disables chat when a model it calls does not exist', async () => {
    vi.mocked(getVirtualModel).mockRejectedValue({ response: { status: 404 } });

    const { result } = render();

    await waitFor(() =>
      expect(result.current).toEqual({
        status: 'disabled',
        reason: 'Model default/llama does not exist.',
      })
    );
  });

  it('does not block chat on a model whose middleware picks the route', async () => {
    vi.mocked(getVirtualModel).mockResolvedValue(
      virtualModel({ request_middleware: [{ name: 'router', config_type: 'route' }] })
    );

    const { result } = render();

    await waitFor(() => expect(getVirtualModel).toHaveBeenCalled());
    expect(modelsGetModel).not.toHaveBeenCalled();
    expect(result.current).toEqual({ status: 'enabled' });
  });
});
