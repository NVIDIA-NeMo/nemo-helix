// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ModelSettingsSection } from '@studio/routes/AnonymizerBuilderRoute/components/ModelSettingsSection';
import {
  activeRolesForStrategy,
  DETECTOR_ROLE,
  STRATEGY_REWRITE,
  STRATEGY_SUBSTITUTE,
} from '@studio/routes/AnonymizerBuilderRoute/constants';
import {
  getAnonymizerFormDefaults,
  type AnonymizerFormData,
} from '@studio/routes/AnonymizerBuilderRoute/schema';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import type { FC, ReactNode } from 'react';
import { FormProvider, useForm, type UseFormReturn } from 'react-hook-form';

vi.mock('@studio/hooks/useWorkspaceFromPath', () => ({ useWorkspaceFromPath: () => 'ws' }));

vi.mock('@studio/routes/AnonymizerBuilderRoute/useAnonymizerModels', () => ({
  useAnonymizerModels: () => ({
    models: [],
    items: [{ label: 'nemotron-3-nano-30b-a3b', value: 'nvidia/nemotron-3-nano-30b-a3b' }],
    isLoading: false,
    applyModel: vi.fn(),
  }),
}));

const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });

const TestWrapper: FC<{ children: ReactNode }> = ({ children }) => {
  const methods = useForm<AnonymizerFormData>({ defaultValues: getAnonymizerFormDefaults() });
  return (
    <QueryClientProvider client={queryClient}>
      <FormProvider {...methods}>{children}</FormProvider>
    </QueryClientProvider>
  );
};

describe('ModelSettingsSection', () => {
  it('offers sampling params for every role except the GLiNER detector', async () => {
    render(
      <TestWrapper>
        <ModelSettingsSection />
      </TestWrapper>
    );

    const triggers = await screen.findAllByTestId('params-dropdown-trigger');
    expect(triggers).toHaveLength(activeRolesForStrategy(STRATEGY_SUBSTITUTE).length - 1);

    expect(
      within(screen.getByTestId(`role-settings-${DETECTOR_ROLE}`)).queryByTestId(
        'params-dropdown-trigger'
      )
    ).not.toBeInTheDocument();
    expect(
      within(screen.getByTestId('role-settings-entity_validator')).getByTestId(
        'params-dropdown-trigger'
      )
    ).toBeInTheDocument();
  });

  it('uses the shared model selector for every role except the GLiNER detector', () => {
    render(
      <TestWrapper>
        <ModelSettingsSection />
      </TestWrapper>
    );

    expect(screen.getAllByTestId('model-select-v2-trigger')).toHaveLength(
      activeRolesForStrategy(STRATEGY_SUBSTITUTE).length - 1
    );
    expect(
      within(screen.getByTestId(`role-settings-${DETECTOR_ROLE}`)).queryByTestId(
        'model-select-v2-trigger'
      )
    ).not.toBeInTheDocument();
  });

  it('copies one role model and its params to every other LLM role after confirming, leaving the detector alone', async () => {
    const user = userEvent.setup();
    const lightning = {
      modelId: 'default/nemotron3-5-lightning',
      model: 'nemotron3-5-lightning',
      provider: 'default/m-station-1',
      params: { temperature: 0.2, max_tokens: 32768 },
    };
    const detector = { modelId: 'builtin', model: '', provider: '' };
    let form: UseFormReturn<AnonymizerFormData> | undefined;
    const Capture: FC<{ children: ReactNode }> = ({ children }) => {
      const methods = useForm<AnonymizerFormData>({
        defaultValues: {
          ...getAnonymizerFormDefaults(),
          strategy: STRATEGY_REWRITE,
          roleModels: { [DETECTOR_ROLE]: detector, entity_validator: lightning },
        },
      });
      form = methods;
      return (
        <QueryClientProvider client={queryClient}>
          <FormProvider {...methods}>{children}</FormProvider>
        </QueryClientProvider>
      );
    };

    render(
      <Capture>
        <ModelSettingsSection />
      </Capture>
    );

    expect(
      within(screen.getByTestId('role-settings-rewriter')).getByRole('button', {
        name: 'Copy to all roles',
      })
    ).toBeDisabled();

    await user.click(
      within(screen.getByTestId('role-settings-entity_validator')).getByRole('button', {
        name: 'Copy to all roles',
      })
    );
    expect(form?.getValues('roleModels.rewriter')).not.toEqual(lightning);

    await user.click(await screen.findByRole('button', { name: 'Copy' }));

    await waitFor(() => {
      expect(form?.getValues('roleModels.rewriter')).toEqual(lightning);
    });
    const roleModels = form?.getValues('roleModels') ?? {};
    activeRolesForStrategy(STRATEGY_REWRITE)
      .filter((role) => role !== DETECTOR_ROLE)
      .forEach((role) => {
        expect(roleModels[role]).toEqual(lightning);
      });
    expect(roleModels[DETECTOR_ROLE]).toEqual(detector);
  });

  it('offers the copy button on every LLM role but not the GLiNER detector', () => {
    render(
      <TestWrapper>
        <ModelSettingsSection />
      </TestWrapper>
    );

    expect(screen.getAllByRole('button', { name: 'Copy to all roles' })).toHaveLength(
      activeRolesForStrategy(STRATEGY_SUBSTITUTE).length - 1
    );
    expect(
      within(screen.getByTestId(`role-settings-${DETECTOR_ROLE}`)).queryByRole('button', {
        name: 'Copy to all roles',
      })
    ).not.toBeInTheDocument();
  });
});
