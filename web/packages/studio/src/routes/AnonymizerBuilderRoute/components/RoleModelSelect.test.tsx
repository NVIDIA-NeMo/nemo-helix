// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { ModelMetadata } from '@nemo/sdk/generated/platform/schema';
import { RoleModelSelect } from '@studio/routes/AnonymizerBuilderRoute/components/RoleModelSelect';
import {
  DEFAULT_MAX_TOKENS_CEILING,
  REPLACE_ROLE,
} from '@studio/routes/AnonymizerBuilderRoute/constants';
import {
  getAnonymizerFormDefaults,
  roleModelSchema,
  type AnonymizerFormData,
} from '@studio/routes/AnonymizerBuilderRoute/schema';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import type { FC } from 'react';
import { FormProvider, useForm, type UseFormReturn } from 'react-hook-form';

const useModelsGetModel = vi.fn();

vi.mock('@studio/hooks/useWorkspaceFromPath', () => ({ useWorkspaceFromPath: () => 'ws' }));

vi.mock('@nemo/sdk/generated/platform/models', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@nemo/sdk/generated/platform/models')>()),
  useModelsGetModel: (...args: unknown[]) => useModelsGetModel(...args),
}));

// The API sends null for an unknown output limit, which the generated type leaves out.
type ServedModelMetadata = Omit<ModelMetadata, 'max_output_tokens'> & {
  max_output_tokens?: number | null;
};

const renderRole = (metadata: ServedModelMetadata = {}) => {
  useModelsGetModel.mockReturnValue({
    data: { workspace: 'ws', name: 'qwen3', metadata },
    isLoading: false,
  });
  let form: UseFormReturn<AnonymizerFormData> | undefined;
  const Harness: FC = () => {
    const methods = useForm<AnonymizerFormData>({
      defaultValues: {
        ...getAnonymizerFormDefaults(),
        roleModels: {
          [REPLACE_ROLE]: { modelId: 'ws/qwen3', model: 'qwen3', provider: 'ws/vllm' },
        },
      },
    });
    form = methods;
    return (
      <QueryClientProvider client={new QueryClient()}>
        <FormProvider {...methods}>
          <RoleModelSelect
            role={REPLACE_ROLE}
            servedModelIds={new Set(['ws/qwen3'])}
            providersLoading={false}
            applyModel={vi.fn()}
          />
        </FormProvider>
      </QueryClientProvider>
    );
  };
  render(<Harness />);
  const trigger = screen.getByTestId('params-dropdown-trigger');
  fireEvent.pointerDown(trigger, { button: 0 });
  fireEvent.click(trigger);
  return { getForm: () => form! };
};

describe('RoleModelSelect reasoning', () => {
  it('looks up the selected model and stores the picked setting on the role', async () => {
    const { getForm } = renderRole({ reasoning: { thinking_toggle: 'enable_thinking' } });

    await userEvent.click(await screen.findByRole('combobox', { name: /Reasoning/ }));
    await userEvent.click(await screen.findByRole('option', { name: 'Off' }));

    expect(useModelsGetModel).toHaveBeenCalledWith('ws', 'qwen3', undefined, expect.anything());
    expect(getForm().getValues(`roleModels.${REPLACE_ROLE}.reasoning`)).toEqual({
      enabled: false,
    });
  });

  it('leaves the reasoning choice out for a model without reasoning metadata', async () => {
    renderRole();

    expect(await screen.findByText('Temperature')).toBeInTheDocument();
    expect(screen.queryByRole('combobox', { name: /Reasoning/ })).not.toBeInTheDocument();
  });

  it('stores a valid role for a model whose output limit is null', async () => {
    const { getForm } = renderRole({ max_output_tokens: null });

    expect(await screen.findByText('Temperature')).toBeInTheDocument();
    expect(
      roleModelSchema.safeParse(getForm().getValues(`roleModels.${REPLACE_ROLE}`)).success
    ).toBe(true);
  });

  it('keeps the usual ceiling for a model with a large context window and no output limit', async () => {
    const { getForm } = renderRole({ context_length: 1048576 });

    expect(await screen.findByText('Temperature')).toBeInTheDocument();
    expect(getForm().getValues(`roleModels.${REPLACE_ROLE}.maxTokensLimit`)).toBe(
      DEFAULT_MAX_TOKENS_CEILING
    );
  });

  it('never asks for more tokens than the context window holds', async () => {
    const { getForm } = renderRole({ context_length: 8192 });

    expect(await screen.findByText('Temperature')).toBeInTheDocument();
    expect(getForm().getValues(`roleModels.${REPLACE_ROLE}.maxTokensLimit`)).toBe(8192);
  });

  it('stores the output limit', async () => {
    const { getForm } = renderRole({ context_length: 131072, max_output_tokens: 4096 });

    expect(await screen.findByText('Temperature')).toBeInTheDocument();
    expect(getForm().getValues(`roleModels.${REPLACE_ROLE}.maxTokensLimit`)).toBe(4096);
  });
});
