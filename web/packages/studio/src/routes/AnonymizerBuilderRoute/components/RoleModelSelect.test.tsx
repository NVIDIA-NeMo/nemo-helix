// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { ModelReasoning } from '@nemo/sdk/generated/platform/schema';
import { RoleModelSelect } from '@studio/routes/AnonymizerBuilderRoute/components/RoleModelSelect';
import { REPLACE_ROLE } from '@studio/routes/AnonymizerBuilderRoute/constants';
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

const renderRole = (reasoning?: ModelReasoning, maxOutputTokens?: number | null) => {
  useModelsGetModel.mockReturnValue({
    data: {
      workspace: 'ws',
      name: 'qwen3',
      metadata: { reasoning, max_output_tokens: maxOutputTokens },
    },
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
    const { getForm } = renderRole({ thinking_toggle: 'enable_thinking' });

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
    const { getForm } = renderRole(undefined, null);

    expect(await screen.findByText('Temperature')).toBeInTheDocument();
    expect(
      roleModelSchema.safeParse(getForm().getValues(`roleModels.${REPLACE_ROLE}`)).success
    ).toBe(true);
  });
});
