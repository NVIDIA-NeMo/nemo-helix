// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { EntitiesSection } from '@studio/routes/AnonymizerBuilderRoute/components/EntitiesSection';
import {
  ENTITY_MODE_AUTO,
  ENTITY_MODE_CUSTOM,
} from '@studio/routes/AnonymizerBuilderRoute/constants';
import {
  type AnonymizerFormData,
  getAnonymizerFormDefaults,
} from '@studio/routes/AnonymizerBuilderRoute/schema';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import type { FC, ReactNode } from 'react';
import { FormProvider, useForm } from 'react-hook-form';

const { mockEntityLabels } = vi.hoisted(() => ({
  mockEntityLabels: vi.fn(),
}));

vi.mock('@nemo/sdk/generated/anonymizer/anonymizer', () => ({
  useAnonymizerListEntityLabels: mockEntityLabels,
}));

beforeEach(() => {
  mockEntityLabels.mockReturnValue({
    data: { data: ['email', 'ssn', 'first_name'] },
    isLoading: false,
  });
});

vi.mock('@studio/hooks/useWorkspaceFromPath', () => ({
  useWorkspaceFromPath: () => 'default',
}));

const TestWrapper: FC<{ defaultValues?: Partial<AnonymizerFormData>; children: ReactNode }> = ({
  defaultValues,
  children,
}) => {
  const methods = useForm<AnonymizerFormData>({
    defaultValues: { ...getAnonymizerFormDefaults(), ...defaultValues },
  });
  return <FormProvider {...methods}>{children}</FormProvider>;
};

describe('EntitiesSection', () => {
  it('states that auto-detect includes the defaults and hides the defaults checkbox', async () => {
    render(
      <TestWrapper defaultValues={{ entityMode: ENTITY_MODE_AUTO }}>
        <EntitiesSection />
      </TestWrapper>
    );

    expect(
      await screen.findByText(/Auto-detect includes all 3 available entities/)
    ).toBeInTheDocument();
    expect(screen.queryByText(/Also include all 3 available entities/)).not.toBeInTheDocument();
  });

  it('offers the defaults checkbox in custom mode', async () => {
    render(
      <TestWrapper defaultValues={{ entityMode: ENTITY_MODE_CUSTOM }}>
        <EntitiesSection />
      </TestWrapper>
    );

    expect(
      await screen.findByText(/Custom mode only outputs the labels selected below/)
    ).toBeInTheDocument();
    expect(screen.getByText('Also include all 3 available entities')).toBeInTheDocument();
  });

  it('shows the loading row in the label picker while labels load', async () => {
    mockEntityLabels.mockReturnValue({ data: undefined, isLoading: true });
    render(
      <TestWrapper defaultValues={{ entityMode: ENTITY_MODE_CUSTOM }}>
        <EntitiesSection />
      </TestWrapper>
    );

    await userEvent.click(screen.getByRole('combobox', { name: 'Entity labels' }));

    const listbox = await screen.findByRole('listbox');
    expect(listbox).toHaveAttribute('aria-busy', 'true');
    expect(listbox).toHaveAttribute('data-empty-message', 'No matching labels.');
    expect(screen.getAllByText('Loading options…')).not.toHaveLength(0);
  });

  it('lists the labels once they load', async () => {
    render(
      <TestWrapper defaultValues={{ entityMode: ENTITY_MODE_CUSTOM }}>
        <EntitiesSection />
      </TestWrapper>
    );

    await userEvent.click(screen.getByRole('combobox', { name: 'Entity labels' }));

    expect(await screen.findByRole('listbox')).not.toHaveAttribute('aria-busy', 'true');
    expect(screen.queryByText('Loading options…')).not.toBeInTheDocument();
  });
});
