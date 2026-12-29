// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { WorkspaceModelSelectProps } from '@nemo/common/src/components/ModelSelectV2';
import type { InferenceParams, ModelEntity, PromptData } from '@nemo/sdk/generated/platform/schema';
import {
  CHAT_INFERENCE_PARAM_FIELDS,
  CHAT_INFERENCE_PARAM_METADATA,
} from '@studio/components/chat/params';
import { ModelChatPanel } from '@studio/components/ModelChatPanel';
import { PLATFORM_BASE_URL } from '@studio/constants/environment';
import { server } from '@studio/mocks/node';
import { mockUseModelChatAvailability } from '@studio/tests/util/mockUseModelChatAvailability';
import { TestProviders } from '@studio/tests/util/TestProviders';
import { act, render, waitFor } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { MemoryRouter } from 'react-router';

// Capture the props that ModelChat receives so we can assert on workspace/model
// routing without spinning up a real chat flow.
const modelChatSpy = vi.fn();

vi.mock('@studio/components/ModelChat', () => ({
  ModelChat: (props: Record<string, unknown>) => {
    modelChatSpy(props);
    return <div data-testid="mock-model-chat" />;
  },
}));

// The model select fetches its own options; its internals are not what we're testing here, only
// the props the panel hands it.
const modelSelectSpy = vi.fn<(props: WorkspaceModelSelectProps) => void>();

vi.mock('@nemo/common/src/components/ModelSelectV2', () => ({
  WorkspaceModelSelect: (props: WorkspaceModelSelectProps) => {
    modelSelectSpy(props);
    return <div data-testid="mock-model-select" />;
  },
}));

const modelEntityMock = vi.hoisted(() => vi.fn<() => ModelEntity | undefined>());

vi.mock('@nemo/common/src/api/models/useModelEntity', () => ({
  useModelEntity: modelEntityMock,
}));

const panelState = (id: number, modelURN: string | null, overrides = {}) => ({
  id,
  collapsed: false,
  modelURN,
  adapter: null,
  roleColor: 'baseline' as const,
  roleLabel: `Panel ${id}`,
  isSinglePanel: true,
  locked: false,
  ...overrides,
});

const renderPanel = (
  modelURN: string | null,
  adapter: string | null = null,
  promptData?: PromptData,
  locked = false
) => {
  return render(
    <TestProviders>
      <MemoryRouter>
        <ModelChatPanel
          panel={panelState(0, modelURN, { adapter, promptData, locked })}
          fallbackWorkspace="route-workspace"
          onToggle={vi.fn()}
          onRemove={vi.fn()}
          onModelChange={vi.fn()}
        />
      </MemoryRouter>
    </TestProviders>
  );
};

const lastSelectProps = (): WorkspaceModelSelectProps => modelSelectSpy.mock.lastCall![0];

describe('ModelChatPanel — URN routing', () => {
  beforeEach(() => {
    modelChatSpy.mockClear();
    modelSelectSpy.mockClear();
  });

  it("routes inference to the model's own workspace (not the route workspace)", () => {
    renderPanel('nvidia/llama-70b');

    expect(modelChatSpy).toHaveBeenCalledWith(
      expect.objectContaining({ workspace: 'nvidia', model: 'llama-70b' })
    );
  });

  it('picks the correct workspace even when two models share the same name', () => {
    // A name-based lookup would have silently bound this panel to whichever workspace's model
    // came first in the list. With URNs end-to-end, the workspace in the URN is used.
    renderPanel('abacusai/llama-70b');

    expect(modelChatSpy).toHaveBeenCalledWith(
      expect.objectContaining({ workspace: 'abacusai', model: 'llama-70b' })
    );
  });

  // An unresolved adapter used to leave the panel enabled and pointed at the base model, so the
  // trigger read "llama-70b / support-v1" while the request went to the base weights.
  it('never sends to the base model while a selected adapter is unresolved', () => {
    renderPanel('nvidia/llama-70b', 'support-v1');

    expect(modelChatSpy).not.toHaveBeenCalledWith(expect.objectContaining({ model: 'llama-70b' }));
    expect(modelChatSpy).toHaveBeenLastCalledWith(
      expect.objectContaining({ model: '', disabled: true })
    );
  });

  it('starts from the saved system prompt and inference params of the panel', () => {
    renderPanel('nvidia/llama-70b', null, {
      system_prompt: 'Be terse.',
      inference_params: { temperature: 0.1, max_tokens: 64 },
    });

    expect(modelChatSpy).toHaveBeenCalledWith(
      expect.objectContaining({
        promptData: {
          system_prompt: 'Be terse.',
          inference_params: { temperature: 0.1, max_tokens: 64 },
        },
      })
    );
  });

  it('fills params missing from the saved prompt with the defaults', () => {
    renderPanel('nvidia/llama-70b', null, { inference_params: { temperature: 0.1 } });

    expect(modelChatSpy).toHaveBeenCalledWith(
      expect.objectContaining({
        promptData: { inference_params: { temperature: 0.1, max_tokens: 512 } },
      })
    );
  });

  it('uses the defaults for params a saved prompt leaves null', () => {
    renderPanel('nvidia/llama-70b', null, {
      // Saved prompts are untyped JSON, so a null can arrive despite the SDK type.
      inference_params: {
        temperature: null,
        max_completion_tokens: null,
        max_tokens: 64,
      } as unknown as InferenceParams,
    });

    expect(modelChatSpy).toHaveBeenCalledWith(
      expect.objectContaining({
        promptData: { inference_params: { temperature: 0.7, max_tokens: 64 } },
      })
    );
  });

  it('prefers a saved max_completion_tokens over max_tokens', () => {
    renderPanel('nvidia/llama-70b', null, {
      inference_params: { max_completion_tokens: 256, max_tokens: 64 },
    });

    expect(modelChatSpy).toHaveBeenCalledWith(
      expect.objectContaining({
        promptData: { inference_params: { temperature: 0.7, max_tokens: 256 } },
      })
    );
  });

  it('hands chat status, reason, and deploy target to the chat so it can explain itself', () => {
    mockUseModelChatAvailability({
      modelChatStatus: 'disabled',
      unavailableReason: 'Provider nvidia/build is ERROR.',
    });
    renderPanel('nvidia/llama-70b');

    expect(modelChatSpy).toHaveBeenLastCalledWith(
      expect.objectContaining({
        disabled: undefined,
        modelChatStatus: 'disabled',
        unavailableReason: 'Provider nvidia/build is ERROR.',
        deployModelRef: 'nvidia/llama-70b',
      })
    );
  });

  it('falls back to the route workspace and disables chat when no model is assigned', () => {
    renderPanel(null);
    // ModelChat still renders, but disabled and showing an empty state; with no
    // model URN it uses the route fallback workspace and an empty model id.
    expect(modelChatSpy).toHaveBeenCalledWith(
      expect.objectContaining({
        workspace: 'route-workspace',
        model: '',
        disabled: true,
        emptyState: expect.objectContaining({ slotHeading: expect.any(String) }),
      })
    );
  });
});

describe('ModelChatPanel — inference params', () => {
  beforeEach(() => {
    modelChatSpy.mockClear();
    modelSelectSpy.mockClear();
  });

  it('edits params through the integrated select, limited to what chat sends', () => {
    renderPanel('nvidia/llama-70b');

    expect(lastSelectProps()).toEqual(
      expect.objectContaining({
        showParams: true,
        paramsIconOnly: true,
        paramsFields: CHAT_INFERENCE_PARAM_FIELDS,
        paramsFieldMetadata: CHAT_INFERENCE_PARAM_METADATA,
        inferenceParams: { temperature: 0.7, max_tokens: 512 },
      })
    );
  });

  it('hides sampling params and passes the type on for an embedding model', () => {
    mockUseModelChatAvailability({ modelType: 'embedding' });
    renderPanel('nvidia/nv-embed-v1');

    expect(lastSelectProps().showParams).toBe(false);
    expect(modelChatSpy).toHaveBeenLastCalledWith(
      expect.objectContaining({ modelType: 'embedding' })
    );
  });

  it('keeps params editable on a locked panel while the model stays fixed', () => {
    renderPanel('nvidia/llama-70b', null, undefined, true);

    expect(lastSelectProps()).toEqual(
      expect.objectContaining({ disabled: true, paramsDisabled: false })
    );
  });

  it('sends changed params with the next chat request', () => {
    renderPanel('nvidia/llama-70b');

    act(() => lastSelectProps().onInferenceParamsChange?.({ temperature: 0, max_tokens: 1024 }));

    expect(modelChatSpy).toHaveBeenLastCalledWith(
      expect.objectContaining({
        promptData: { inference_params: { temperature: 0, max_tokens: 1024 } },
      })
    );
  });

  it("keeps each panel's params independent", () => {
    render(
      <TestProviders>
        <MemoryRouter>
          {[0, 1].map((id) => (
            <ModelChatPanel
              key={id}
              panel={panelState(id, `nvidia/model-${id}`, { isSinglePanel: false })}
              fallbackWorkspace="route-workspace"
              onToggle={vi.fn()}
              onRemove={vi.fn()}
              onModelChange={vi.fn()}
            />
          ))}
        </MemoryRouter>
      </TestProviders>
    );
    const firstPanelSelect = modelSelectSpy.mock.calls.find(
      ([props]) => props.value?.model === 'nvidia/model-0'
    )![0];

    act(() => firstPanelSelect.onInferenceParamsChange?.({ temperature: 1.5, max_tokens: 512 }));

    const lastChatPropsFor = (model: string) =>
      modelChatSpy.mock.calls.filter(([props]) => props.model === model).at(-1)![0];
    expect(lastChatPropsFor('model-0').promptData).toEqual({
      inference_params: { temperature: 1.5, max_tokens: 512 },
    });
    expect(lastChatPropsFor('model-1').promptData).toEqual({
      inference_params: { temperature: 0.7, max_tokens: 512 },
    });
  });
});

describe('ModelChatPanel — max tokens', () => {
  const withOutputLimit = (max_output_tokens: number) =>
    modelEntityMock.mockReturnValue({
      name: 'llama-70b',
      workspace: 'nvidia',
      metadata: { max_output_tokens },
    } as ModelEntity);

  beforeEach(() => {
    modelChatSpy.mockClear();
    modelSelectSpy.mockClear();
  });

  afterEach(() => {
    modelEntityMock.mockReset();
  });

  it("caps Max Tokens at the model's output limit", () => {
    withOutputLimit(32768);
    renderPanel('nvidia/llama-70b');

    expect(lastSelectProps().paramsFieldMetadata?.max_tokens?.max).toBe(32768);
  });

  it("keeps chat's usual ceiling for a model that reports only a context window", () => {
    modelEntityMock.mockReturnValue({
      name: 'llama-70b',
      workspace: 'nvidia',
      metadata: { context_length: 1048576 },
    } as ModelEntity);
    renderPanel('nvidia/llama-70b');

    expect(lastSelectProps().paramsFieldMetadata?.max_tokens?.max).toBe(
      CHAT_INFERENCE_PARAM_METADATA.max_tokens.max
    );
  });

  it('sends a value chosen above a smaller model limit at that limit', () => {
    withOutputLimit(32768);
    renderPanel('nvidia/llama-70b');
    act(() => lastSelectProps().onInferenceParamsChange?.({ temperature: 0.7, max_tokens: 32768 }));

    withOutputLimit(8192);
    act(() => lastSelectProps().onInferenceParamsChange?.({ temperature: 0.5 }));

    expect(lastSelectProps().inferenceParams?.max_tokens).toBe(8192);
    expect(modelChatSpy).toHaveBeenLastCalledWith(
      expect.objectContaining({
        promptData: { inference_params: { temperature: 0.5, max_tokens: 8192 } },
      })
    );
  });
});

describe('ModelChatPanel — reasoning', () => {
  const reasoningControls = { effort_levels: ['low', 'high'] };

  const serveReasoning = (reasoning: NonNullable<ModelEntity['metadata']>['reasoning']) => {
    const entity = {
      name: 'llama-70b',
      workspace: 'nvidia',
      metadata: { reasoning },
    } as ModelEntity;
    modelEntityMock.mockReturnValue(entity);
    server.use(
      http.get(`${PLATFORM_BASE_URL}/apis/models/v2/workspaces/:workspace/models/:name`, () =>
        HttpResponse.json(entity)
      )
    );
  };

  const reasoningLoaded = () =>
    waitFor(() => expect(lastSelectProps().paramsReasoning?.choices).toBeDefined());

  beforeEach(() => {
    modelChatSpy.mockClear();
    modelSelectSpy.mockClear();
    serveReasoning(reasoningControls);
  });

  afterEach(() => {
    modelEntityMock.mockReset();
  });

  it("offers the selected model's reasoning controls in the params menu", async () => {
    renderPanel('nvidia/llama-70b');
    await reasoningLoaded();

    expect(lastSelectProps().paramsReasoning).toEqual(
      expect.objectContaining({
        choices: { efforts: ['low', 'high'], canTurnOff: false, canTurnOn: true },
        value: undefined,
      })
    );
    expect(modelChatSpy).toHaveBeenLastCalledWith(
      expect.objectContaining({ reasoning: undefined })
    );
  });

  it('sends the picked reasoning setting with the next chat request', async () => {
    renderPanel('nvidia/llama-70b');
    await reasoningLoaded();

    act(() => lastSelectProps().paramsReasoning?.onChange({ effort: 'high' }));

    expect(lastSelectProps().paramsReasoning?.value).toEqual({ effort: 'high' });
    expect(modelChatSpy).toHaveBeenLastCalledWith(
      expect.objectContaining({ reasoning: { effort: 'high' } })
    );
  });

  it('keeps the reasoning budget below Max Tokens in the request', async () => {
    serveReasoning({ thinking_toggle: 'enable_thinking', budget: { field: 'b', maximum: 32768 } });
    renderPanel('nvidia/llama-70b');
    await reasoningLoaded();

    expect(lastSelectProps().paramsReasoning?.choices?.budget?.maximum).toBe(511);

    act(() => lastSelectProps().paramsReasoning?.onChange({ enabled: true, max_tokens: 2048 }));

    expect(modelChatSpy).toHaveBeenLastCalledWith(
      expect.objectContaining({ reasoning: { enabled: true, max_tokens: 511 } })
    );
  });

  it("keeps a budget typed under the model's minimum in the input while sending the minimum", async () => {
    serveReasoning({ thinking_toggle: 'enable_thinking', budget: { field: 'b', minimum: 128 } });
    renderPanel('nvidia/llama-70b');
    await reasoningLoaded();

    act(() => lastSelectProps().paramsReasoning?.onChange({ enabled: true, max_tokens: 2 }));

    expect(lastSelectProps().paramsReasoning?.value).toEqual({ enabled: true, max_tokens: 2 });
    expect(modelChatSpy).toHaveBeenLastCalledWith(
      expect.objectContaining({ reasoning: { enabled: true, max_tokens: 128 } })
    );
  });

  it('drops the reasoning setting when the panel switches models', () => {
    const panel = (modelURN: string) => (
      <TestProviders>
        <MemoryRouter>
          <ModelChatPanel
            panel={panelState(0, modelURN)}
            fallbackWorkspace="route-workspace"
            onToggle={vi.fn()}
            onRemove={vi.fn()}
            onModelChange={vi.fn()}
          />
        </MemoryRouter>
      </TestProviders>
    );
    const { rerender } = render(panel('nvidia/llama-70b'));
    act(() => lastSelectProps().paramsReasoning?.onChange({ effort: 'high' }));

    rerender(panel('nvidia/other-model'));

    expect(modelChatSpy).toHaveBeenLastCalledWith(
      expect.objectContaining({ model: 'other-model', reasoning: undefined })
    );
  });

  it('does not bring back an earlier choice when the panel returns to a model', async () => {
    const panel = (modelURN: string) => (
      <TestProviders>
        <MemoryRouter>
          <ModelChatPanel
            panel={panelState(0, modelURN)}
            fallbackWorkspace="route-workspace"
            onToggle={vi.fn()}
            onRemove={vi.fn()}
            onModelChange={vi.fn()}
          />
        </MemoryRouter>
      </TestProviders>
    );
    const { rerender } = render(panel('nvidia/llama-70b'));
    await reasoningLoaded();
    act(() => lastSelectProps().paramsReasoning?.onChange({ effort: 'high' }));
    expect(lastSelectProps().paramsReasoning?.value).toEqual({ effort: 'high' });

    rerender(panel('nvidia/other-model'));
    rerender(panel('nvidia/llama-70b'));
    await reasoningLoaded();

    expect(lastSelectProps().paramsReasoning?.value).toBeUndefined();
    expect(modelChatSpy).toHaveBeenLastCalledWith(
      expect.objectContaining({ model: 'llama-70b', reasoning: undefined })
    );
  });
});
