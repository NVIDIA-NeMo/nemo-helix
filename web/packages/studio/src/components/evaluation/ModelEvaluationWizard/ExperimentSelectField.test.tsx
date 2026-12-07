// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getListExperimentsQueryKey } from '@nemo/sdk/generated/platform/experiments';
import {
  EVALUATION_FORM_DEFAULTS,
  type EvaluationFormValues,
} from '@studio/components/evaluation/EvalWizard/types';
import { ExperimentSelectField } from '@studio/components/evaluation/ModelEvaluationWizard/ExperimentSelectField';
import { mockApiUrl } from '@studio/mocks/mockApiUrl';
import { server } from '@studio/mocks/node';
import { render, screen } from '@studio/tests/util/render';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { FormProvider, useForm, useWatch } from 'react-hook-form';

const WORKSPACE = 'test-workspace';

const experiment = (name: string, type?: 'model' | 'agent') => ({
  id: `${name}-id`,
  name,
  workspace: WORKSPACE,
  default_sort: '-created_at',
  ...(type ? { type } : {}),
});

/** Shows the form's `experiment` value, which is what the wizard submits. */
const Harness = ({ initial = '' }: { initial?: string }) => {
  const form = useForm<EvaluationFormValues>({
    defaultValues: { ...EVALUATION_FORM_DEFAULTS, experiment: initial },
  });
  const value = useWatch({ control: form.control, name: 'experiment' });
  return (
    <FormProvider {...form}>
      <ExperimentSelectField workspace={WORKSPACE} />
      <output aria-label="chosen experiment">{value}</output>
    </FormProvider>
  );
};

describe('ExperimentSelectField', () => {
  beforeEach(() => {
    server.use(
      http.get(mockApiUrl(getListExperimentsQueryKey, ':workspace'), () =>
        HttpResponse.json({
          data: [
            experiment('agent-experiment', 'agent'),
            experiment('untyped-experiment'),
            experiment('model-experiment', 'model'),
          ],
          pagination: {
            page: 1,
            page_size: 100,
            current_page_size: 3,
            total_pages: 1,
            total_results: 3,
          },
        })
      )
    );
  });

  it('lists model and untyped experiments before agent ones, and hides none', async () => {
    render(<Harness />);

    await userEvent.click(await screen.findByRole('combobox', { name: /^Experiment/ }));

    const names = (await screen.findAllByRole('option')).map((option) => option.textContent);
    expect(names.map((text) => text?.replace(/(Model|Agent)$/, ''))).toEqual([
      'No experiment',
      'untyped-experiment',
      'model-experiment',
      'agent-experiment',
      'Create new experiment',
    ]);
  });

  it('puts the chosen experiment in the form, and clears it again with "No experiment"', async () => {
    render(<Harness />);
    const chosen = screen.getByLabelText('chosen experiment');

    await userEvent.click(await screen.findByRole('combobox', { name: /^Experiment/ }));
    await userEvent.click(await screen.findByRole('option', { name: /^model-experiment/ }));
    expect(chosen).toHaveTextContent('model-experiment');

    await userEvent.click(screen.getByRole('combobox', { name: /^Experiment/ }));
    await userEvent.click(await screen.findByRole('option', { name: 'No experiment' }));
    expect(chosen).toBeEmptyDOMElement();
  });

  it('opens the create dialog, preset to a model experiment, from "Create new experiment"', async () => {
    render(<Harness />);

    await userEvent.click(await screen.findByRole('combobox', { name: /^Experiment/ }));
    await userEvent.click(await screen.findByRole('option', { name: 'Create new experiment' }));

    expect(await screen.findByRole('radio', { name: 'Model' })).toBeChecked();
  });
});
