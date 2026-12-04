// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { ModelProvider, ServedModelMapping } from '@nemo/sdk/generated/platform/schema';
import { listModelProvidersHandler } from '@studio/mocks/handlers/models';
import { server } from '@studio/mocks/node';
import { PiiReplacementSettings } from '@studio/routes/SafeSynthesizerNewRoute/components/PiiReplacementSettings';
import {
  type SafeSynthesizerFormData,
  getSafeSynthesizerFormDefaults,
} from '@studio/routes/SafeSynthesizerNewRoute/schema';
import { servedModelOptions } from '@studio/routes/SafeSynthesizerNewRoute/servedModelOptions';
import { render, screen, waitFor } from '@studio/tests/util/render';
import userEvent from '@testing-library/user-event';
import type { ReactNode } from 'react';
import { FormProvider, useForm, useWatch } from 'react-hook-form';

vi.mock('@studio/hooks/useWorkspaceFromPath', () => ({
  useWorkspaceFromPath: () => 'test-workspace',
}));

const served = (servedModelName: string): ServedModelMapping => ({
  model_entity_id: `test-workspace/${servedModelName.replace('/', '-')}`,
  served_model_name: servedModelName,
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

const modelSelect = () => screen.findByRole('combobox', { name: /^PII detection model/ });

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
    expect(new Set(options.map((option) => option.key)).size).toBe(3);
  });
});

describe('PiiReplacementSettings', () => {
  beforeEach(() => {
    server.use(
      listModelProvidersHandler([
        provider('test-workspace', 'pii-provider', [served('nvidia/nemotron')]),
        provider('shared', 'nim-provider', [served('meta/llama')]),
      ])
    );
  });

  it('writes the provider and served model name when a model is picked', async () => {
    const user = userEvent.setup();
    renderSettings();

    await user.click(await modelSelect());
    await waitFor(() => {
      expect(screen.getAllByRole('option').map((option) => option.textContent)).toEqual([
        'nvidia/nemotron',
        'meta/llama',
      ]);
    });
    await user.click(screen.getByRole('option', { name: 'meta/llama' }));

    await waitFor(() => {
      expect(screen.getByTestId('pii-model-provider')).toHaveTextContent('shared/nim-provider');
    });
    expect(screen.getByTestId('pii-model-id')).toHaveTextContent('meta/llama');
    expect(screen.queryByRole('textbox', { name: /^Model ID/ })).not.toBeInTheDocument();
    expect(await modelSelect()).toHaveTextContent('meta/llama (shared/nim-provider)');
  });

  it('narrows the models by provider name when searching', async () => {
    const user = userEvent.setup();
    renderSettings();

    await user.click(await modelSelect());
    await user.type(await screen.findByPlaceholderText('Search models or providers...'), 'nim');

    await waitFor(() => {
      expect(screen.getAllByRole('option').map((option) => option.textContent)).toEqual([
        'meta/llama',
      ]);
    });
  });

  it('hides the model fields when PII replacement is turned off', async () => {
    const user = userEvent.setup();
    renderSettings();

    await modelSelect();
    await user.click(screen.getByRole('switch', { name: 'Enable PII replacement' }));

    await waitFor(() => {
      expect(screen.queryByRole('combobox')).not.toBeInTheDocument();
    });
  });

  it('switches to a provider select and model ID input for an unlisted model', async () => {
    const user = userEvent.setup();
    renderSettings();

    await modelSelect();
    await user.click(
      screen.getByRole('button', { name: 'Model not listed? Enter a provider and model ID' })
    );
    await user.click(screen.getByRole('combobox', { name: /^Model provider/ }));
    await user.click(await screen.findByRole('option', { name: 'shared/nim-provider' }));
    await user.type(screen.getByRole('textbox', { name: /^Model ID/ }), 'custom/model');

    await waitFor(() => {
      expect(screen.getByTestId('pii-model-provider')).toHaveTextContent('shared/nim-provider');
    });
    expect(screen.getByTestId('pii-model-id')).toHaveTextContent('custom/model');

    await user.click(screen.getByRole('button', { name: 'Pick from served models' }));
    expect(await modelSelect()).toBeInTheDocument();
  });

  it('starts in manual entry when no provider lists served models', async () => {
    server.use(listModelProvidersHandler([provider('test-workspace', 'raw-endpoint')]));
    renderSettings();

    expect(await screen.findByRole('textbox', { name: /^Model ID/ })).toBeInTheDocument();
    expect(screen.getByRole('combobox', { name: /^Model provider/ })).toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: 'Pick from served models' })
    ).not.toBeInTheDocument();
  });

  it('starts in manual entry when the form holds a model no provider lists', async () => {
    const defaults = getSafeSynthesizerFormDefaults();
    defaults.spec.pii_model_provider = 'shared/nim-provider';
    defaults.spec.config.replace_pii = { llm: { model_id: 'custom/model' } };
    renderSettings(defaults);

    expect(await screen.findByRole('textbox', { name: /^Model ID/ })).toHaveValue('custom/model');
  });

  it('says so when the workspace has no model providers', async () => {
    server.use(listModelProvidersHandler([]));
    renderSettings();

    expect(
      await screen.findByText(
        'No model providers in this workspace. Add one under Inference Providers.'
      )
    ).toBeInTheDocument();
  });
});
