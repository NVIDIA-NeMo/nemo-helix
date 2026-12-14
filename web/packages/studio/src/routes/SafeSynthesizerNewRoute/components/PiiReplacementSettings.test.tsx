// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type {
  ModelEntity,
  ModelProvider,
  ServedModelMapping,
} from '@nemo/sdk/generated/platform/schema';
import {
  listModelProvidersErrorHandler,
  listModelProvidersHandler,
  listModelsHandler,
} from '@studio/mocks/handlers/models';
import { server } from '@studio/mocks/node';
import {
  NO_SERVED_MODELS,
  PiiReplacementSettings,
} from '@studio/routes/SafeSynthesizerNewRoute/components/PiiReplacementSettings';
import {
  type SafeSynthesizerFormData,
  getSafeSynthesizerFormDefaults,
} from '@studio/routes/SafeSynthesizerNewRoute/schema';
import {
  isKnownNonChatModel,
  servedModelOptions,
} from '@studio/routes/SafeSynthesizerNewRoute/servedModelOptions';
import { render, screen, waitFor } from '@studio/tests/util/render';
import userEvent from '@testing-library/user-event';
import type { ReactNode } from 'react';
import { FormProvider, useForm, useWatch } from 'react-hook-form';

vi.mock('@studio/hooks/useWorkspaceFromPath', () => ({
  useWorkspaceFromPath: () => 'test-workspace',
}));

const entityName = (servedModelName: string) => servedModelName.replace('/', '-');

const served = (servedModelName: string): ServedModelMapping => ({
  model_entity_id: `test-workspace/${entityName(servedModelName)}`,
  served_model_name: servedModelName,
});

const model = (name: string, overrides: Partial<ModelEntity> = {}): ModelEntity => ({
  id: name,
  name,
  workspace: 'test-workspace',
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-01T00:00:00Z',
  ...overrides,
});

const provider = (
  workspace: string,
  name: string,
  servedModels: ServedModelMapping[] = []
): ModelProvider => ({
  workspace,
  name,
  host_url: 'https://example.com',
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-01T00:00:00Z',
  served_models: servedModels,
});

const FormWrapper = ({
  children,
  defaults,
}: {
  children: ReactNode;
  defaults: SafeSynthesizerFormData;
}) => {
  const methods = useForm<SafeSynthesizerFormData>({ defaultValues: defaults });
  return <FormProvider {...methods}>{children}</FormProvider>;
};

const PiiValuesProbe = () => {
  const providerRef = useWatch<SafeSynthesizerFormData>({ name: 'spec.pii_model_provider' });
  const modelId = useWatch<SafeSynthesizerFormData>({
    name: 'spec.config.replace_pii.llm.model_id',
  });
  return (
    <>
      <div data-testid="pii-model-provider">{String(providerRef)}</div>
      <div data-testid="pii-model-id">{String(modelId)}</div>
    </>
  );
};

const renderSettings = (defaults = getSafeSynthesizerFormDefaults()) =>
  render(
    <FormWrapper defaults={defaults}>
      <PiiReplacementSettings />
      <PiiValuesProbe />
    </FormWrapper>
  );

const modelSelect = () => screen.findByTestId('model-select-v2-trigger');

const listedModels = () => screen.getAllByRole('menuitem').map((item) => item.textContent?.trim());

describe('servedModelOptions', () => {
  it('lists every served model of every provider with its provider reference', () => {
    const options = servedModelOptions([
      provider('ws', 'a', [served('nvidia/nemotron'), served('meta/llama')]),
      provider('shared', 'b', [served('nvidia/nemotron')]),
      provider('ws', 'empty'),
    ]);

    expect(options.map(({ provider: ref, servedModelName }) => [ref, servedModelName])).toEqual([
      ['ws/a', 'nvidia/nemotron'],
      ['ws/a', 'meta/llama'],
      ['shared/b', 'nvidia/nemotron'],
    ]);
  });
});

describe('isKnownNonChatModel', () => {
  it.each([
    ['fastino-gliner2-pii', {}],
    ['nvidia-privacy-filter', {}],
    ['snowflake-arctic-embed-l', {}],
    ['nvidia-rerank-qa', {}],
    ['plain-name', { metadata: { capabilities: ['embedding'] } }],
    ['flux-3-image-klein', { metadata: { output_modalities: ['text'] } }],
    ['plain-painter', { metadata: { output_modalities: ['image'] } }],
    ['orpheus-tts', { metadata: { output_modalities: ['text'] } }],
  ] as const)('drops %s', (name, overrides) => {
    expect(isKnownNonChatModel(model(name, overrides as Partial<ModelEntity>))).toBe(true);
  });

  it('keeps chat models, including ones without metadata', () => {
    expect(isKnownNonChatModel(model('claude-opus-5-5'))).toBe(false);
    expect(
      isKnownNonChatModel(
        model('google-diffusiongemma-26b', {
          metadata: { input_modalities: ['text', 'image'], output_modalities: ['text'] },
        })
      )
    ).toBe(false);
    expect(
      isKnownNonChatModel(
        model('nvidia-nemotron', { metadata: { capabilities: ['tool_calling'] } })
      )
    ).toBe(false);
  });
});

describe('PiiReplacementSettings', () => {
  beforeEach(() => {
    server.use(
      listModelProvidersHandler([
        provider('test-workspace', 'pii-provider', [served('nvidia/nemotron')]),
        provider('shared', 'nim-provider', [
          served('meta/llama'),
          served('snowflake/arctic-embed'),
          served('fastino/gliner2-pii'),
        ]),
      ]),
      listModelsHandler([
        model('fastino-gliner2-pii'),
        model('meta-llama'),
        model('nvidia-nemotron'),
        model('snowflake-arctic-embed'),
        model('unserved-model'),
      ])
    );
  });

  it('lists only served chat models and writes the pick into the form', async () => {
    const user = userEvent.setup();
    renderSettings();

    await user.click(await modelSelect());
    await waitFor(() => {
      expect(listedModels()).toEqual(['meta-llama', 'nvidia-nemotron']);
    });
    await user.click(screen.getByRole('menuitem', { name: 'meta-llama' }));

    await waitFor(() => {
      expect(screen.getByTestId('pii-model-provider')).toHaveTextContent('shared/nim-provider');
    });
    expect(screen.getByTestId('pii-model-id')).toHaveTextContent('meta/llama');
  });

  it('hides the model fields when PII replacement is turned off', async () => {
    const user = userEvent.setup();
    renderSettings();

    await modelSelect();
    await user.click(screen.getByRole('switch', { name: 'Enable PII replacement' }));

    await waitFor(() => {
      expect(screen.queryByTestId('model-select-v2-trigger')).not.toBeInTheDocument();
    });
  });

  it('clears a model no provider lists so submission needs a new pick', async () => {
    const defaults = getSafeSynthesizerFormDefaults();
    defaults.spec.pii_model_provider = 'shared/nim-provider';
    defaults.spec.config.replace_pii = { llm: { model_id: 'custom/model' } };
    renderSettings(defaults);

    expect(await modelSelect()).toHaveTextContent('Select a model');
    await waitFor(() => {
      expect(screen.getByTestId('pii-model-provider')).toHaveTextContent(/^$/);
    });
    expect(screen.getByTestId('pii-model-id')).toHaveTextContent(/^$/);
  });

  it('keeps a held model when the provider lookup fails', async () => {
    server.use(listModelProvidersErrorHandler());
    const defaults = getSafeSynthesizerFormDefaults();
    defaults.spec.pii_model_provider = 'shared/nim-provider';
    defaults.spec.config.replace_pii = { llm: { model_id: 'meta/llama' } };
    renderSettings(defaults);

    await screen.findByText(NO_SERVED_MODELS);
    expect(screen.getByTestId('pii-model-provider')).toHaveTextContent('shared/nim-provider');
    expect(screen.getByTestId('pii-model-id')).toHaveTextContent('meta/llama');
  });

  it.each([
    ['no model providers', []],
    ['no provider listing served models', [provider('test-workspace', 'raw-endpoint')]],
  ])('says so when the workspace has %s', async (_, providers) => {
    server.use(listModelProvidersHandler(providers));
    renderSettings();

    expect(await screen.findByText(NO_SERVED_MODELS)).toBeInTheDocument();
  });
});
