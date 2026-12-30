// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { MockToastProvider } from '@nemo/common/src/tests/MockToastProvider';
import { getGetEvaluationQueryKey } from '@nemo/sdk/generated/platform/evaluations';
import type { ExperimentResponse } from '@nemo/sdk/generated/platform/schema';
import { AddToGroupModal } from '@studio/components/dataViews/ExperimentDataView/AddToGroupModal';
import type { EvaluationRow } from '@studio/components/dataViews/ExperimentDataView/useExperimentEvaluations';
import { mockApiUrl } from '@studio/mocks/mockApiUrl';
import { server } from '@studio/mocks/node';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';

// Hoisted mocks for the SDK hooks the modal calls.
const { mockPatchEvaluation, mockCreateMutateAsync, mockUseListExperiments } = vi.hoisted(() => ({
  mockPatchEvaluation: vi.fn(),
  mockCreateMutateAsync: vi.fn<(...args: unknown[]) => Promise<unknown>>(),
  mockUseListExperiments: vi.fn<() => { data: unknown; isLoading: boolean }>(),
}));

vi.mock('@nemo/sdk/generated/platform/experiments', async () => {
  const actual = await vi.importActual<typeof import('@nemo/sdk/generated/platform/experiments')>(
    '@nemo/sdk/generated/platform/experiments'
  );
  return {
    ...actual,
    useListExperiments: () => mockUseListExperiments(),
    useCreateExperiment: () => ({ mutateAsync: mockCreateMutateAsync, isPending: false }),
  };
});

vi.mock('@nemo/sdk/generated/platform/evaluations', async () => {
  const actual = await vi.importActual<typeof import('@nemo/sdk/generated/platform/evaluations')>(
    '@nemo/sdk/generated/platform/evaluations'
  );
  return {
    ...actual,
    patchEvaluation: mockPatchEvaluation,
  };
});

const makeGroup = (id: string, name: string): ExperimentResponse => ({
  id,
  name,
  workspace: 'default',
  default_sort: '-created_at',
});

const GROUPS: ExperimentResponse[] = [
  makeGroup('g1', 'Alpha benchmarks'),
  makeGroup('g2', 'Beta benchmarks'),
  makeGroup('g3', 'Gamma benchmarks'),
];

const makeEvaluation = (name: string, experimentIds: string[]): EvaluationRow =>
  ({ id: name, name, experiment_ids: experimentIds }) as unknown as EvaluationRow;

// eval-1 is only in g1; eval-2 is in g1 and g2. So g1 (all members) is excluded, but g2 (only some
// members) is still offered, as is g3 (no members).
const EVALUATIONS = [makeEvaluation('eval-1', ['g1']), makeEvaluation('eval-2', ['g1', 'g2'])];

function makeWrapper() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return ({ children }: { children: React.ReactNode }) => (
    <MockToastProvider>
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    </MockToastProvider>
  );
}

function renderModal(evaluations: EvaluationRow[] = EVALUATIONS) {
  const Wrapper = makeWrapper();
  const onSuccess = vi.fn();
  const utils = render(
    <Wrapper>
      <AddToGroupModal
        open
        onClose={vi.fn()}
        onSuccess={onSuccess}
        workspace="default"
        evaluations={evaluations}
      />
    </Wrapper>
  );
  return { ...utils, onSuccess };
}

describe('AddToGroupModal', () => {
  beforeEach(() => {
    server.use(
      ...EVALUATIONS.map((evaluation) =>
        http.get(mockApiUrl(getGetEvaluationQueryKey, 'default', evaluation.name), () =>
          HttpResponse.json(evaluation)
        )
      )
    );
    mockPatchEvaluation.mockReset();
    mockPatchEvaluation.mockResolvedValue(undefined);
    mockCreateMutateAsync.mockReset();
    mockCreateMutateAsync.mockResolvedValue(makeGroup('g-new', 'Regression suite'));
    mockUseListExperiments.mockReset();
    mockUseListExperiments.mockReturnValue({
      data: { data: GROUPS },
      isLoading: false,
    });
  });

  it('offers "Create new experiment" plus only groups not every selected evaluation already belongs to', async () => {
    const user = userEvent.setup();
    renderModal();
    await user.click(screen.getByRole('combobox', { name: /experiment/i }));
    expect(
      await screen.findByRole('option', { name: /create new experiment/i })
    ).toBeInTheDocument();
    // g1: both evals are members -> excluded. g2: only eval-2 is a member -> still offered. g3: none.
    expect(screen.getByRole('option', { name: 'Beta benchmarks' })).toBeInTheDocument();
    expect(screen.getByRole('option', { name: 'Gamma benchmarks' })).toBeInTheDocument();
    expect(screen.queryByRole('option', { name: 'Alpha benchmarks' })).not.toBeInTheDocument();
  });

  it('adds every selected evaluation to the chosen group and clears the selection', async () => {
    const user = userEvent.setup();
    const { onSuccess } = renderModal();

    await user.click(screen.getByRole('combobox', { name: /experiment/i }));
    await user.click(await screen.findByRole('option', { name: 'Gamma benchmarks' }));
    await user.click(screen.getByRole('button', { name: 'Add' }));

    expect(mockCreateMutateAsync).not.toHaveBeenCalled();
    await waitFor(() => expect(mockPatchEvaluation).toHaveBeenCalledTimes(2));
    expect(mockPatchEvaluation).toHaveBeenCalledWith('default', 'eval-1', {
      experiment_ids: ['g1', 'g3'],
    });
    expect(mockPatchEvaluation).toHaveBeenCalledWith('default', 'eval-2', {
      experiment_ids: ['g1', 'g2', 'g3'],
    });
    await waitFor(() => expect(onSuccess).toHaveBeenCalledTimes(1));
  });

  it('adds to the server memberships rather than the captured selection memberships', async () => {
    const user = userEvent.setup();
    const evaluation = makeEvaluation('eval-1', ['g1']);
    let serverMemberships = ['g1'];
    server.use(
      http.get(mockApiUrl(getGetEvaluationQueryKey, 'default', evaluation.name), () =>
        HttpResponse.json({ ...evaluation, experiment_ids: serverMemberships })
      )
    );
    const { onSuccess } = renderModal([evaluation]);

    await user.click(screen.getByRole('combobox', { name: /experiment/i }));
    await user.click(await screen.findByRole('option', { name: 'Gamma benchmarks' }));
    serverMemberships = ['g2'];
    await user.click(screen.getByRole('button', { name: 'Add' }));

    await waitFor(() => expect(onSuccess).toHaveBeenCalledOnce());
    expect(mockPatchEvaluation).toHaveBeenCalledExactlyOnceWith('default', evaluation.name, {
      experiment_ids: ['g2', 'g3'],
    });
  });

  it('adds the remaining evaluations and warns when part of a batch fails', async () => {
    mockPatchEvaluation.mockImplementation(async (_workspace: string, name: string) => {
      if (name === 'eval-1') {
        throw new Error('Write rejected');
      }
    });
    const { onSuccess } = renderModal();
    const user = userEvent.setup();

    await user.click(screen.getByRole('combobox', { name: /experiment/i }));
    await user.click(await screen.findByRole('option', { name: 'Gamma benchmarks' }));
    await user.click(screen.getByRole('button', { name: 'Add' }));

    expect(await screen.findByTestId('mock-toast-warning')).toHaveTextContent(
      `Added to "Gamma benchmarks", but 1 of 2 evaluations couldn't be added.`
    );
    expect(mockPatchEvaluation).toHaveBeenCalledWith('default', 'eval-2', {
      experiment_ids: ['g1', 'g2', 'g3'],
    });
    expect(onSuccess).toHaveBeenCalledOnce();
  });

  it('creates a new group then adds every selected evaluation to it', async () => {
    const user = userEvent.setup();
    const { onSuccess } = renderModal();

    await user.click(screen.getByRole('combobox', { name: /experiment/i }));
    await user.click(await screen.findByRole('option', { name: /create new experiment/i }));
    await user.type(screen.getByRole('textbox', { name: /^name$/i }), 'regression-suite');
    await user.click(screen.getByRole('button', { name: 'Create & add' }));

    expect(mockCreateMutateAsync).toHaveBeenCalledWith({
      workspace: 'default',
      data: expect.objectContaining({ name: 'regression-suite' }),
    });
    // Added to the id returned by the create call.
    await waitFor(() => expect(mockPatchEvaluation).toHaveBeenCalledTimes(2));
    expect(mockPatchEvaluation).toHaveBeenCalledWith('default', 'eval-1', {
      experiment_ids: ['g1', 'g-new'],
    });
    expect(mockPatchEvaluation).toHaveBeenCalledWith('default', 'eval-2', {
      experiment_ids: ['g1', 'g2', 'g-new'],
    });
    await waitFor(() => expect(onSuccess).toHaveBeenCalledTimes(1));
  });

  it('still offers "Create new experiment" when every group already contains all selected evaluations', async () => {
    const user = userEvent.setup();
    mockUseListExperiments.mockReturnValue({
      data: { data: [makeGroup('g1', 'Alpha benchmarks')] },
      isLoading: false,
    });
    renderModal([makeEvaluation('eval-1', ['g1']), makeEvaluation('eval-2', ['g1'])]);

    const trigger = screen.getByRole('combobox', { name: /experiment/i });
    expect(trigger).toBeEnabled();
    await user.click(trigger);
    expect(
      await screen.findByRole('option', { name: /create new experiment/i })
    ).toBeInTheDocument();
    expect(screen.queryByRole('option', { name: 'Alpha benchmarks' })).not.toBeInTheDocument();
  });

  it('leaves create mode when an existing group is chosen after "Create new experiment"', async () => {
    const user = userEvent.setup();
    renderModal();

    const trigger = screen.getByRole('combobox', { name: /experiment/i });
    await user.click(trigger);
    await user.click(await screen.findByRole('option', { name: /create new experiment/i }));
    // The action never becomes the Select's value; it only switches the modal into create mode.
    expect(trigger).toHaveTextContent('New experiment');
    expect(screen.getByRole('textbox', { name: /^name$/i })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Create & add' })).toBeDisabled();

    await user.click(trigger);
    await user.click(await screen.findByRole('option', { name: 'Beta benchmarks' }));

    expect(trigger).toHaveTextContent('Beta benchmarks');
    expect(screen.queryByRole('textbox', { name: /^name$/i })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Add' })).toBeEnabled();
  });
});
