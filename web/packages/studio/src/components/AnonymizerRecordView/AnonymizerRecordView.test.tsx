// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { AnonymizerRecordView } from '@studio/components/AnonymizerRecordView/AnonymizerRecordView';
import { readRecordEvaluation } from '@studio/components/AnonymizerRecordView/evaluation';
import { buildAnonymizerRecord } from '@studio/components/AnonymizerRecordView/parse';
import {
  rewriteEvaluationRow,
  substituteEvaluationRow,
  traceRow,
} from '@studio/components/AnonymizerRecordView/testFixtures';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import type { FC } from 'react';
import { MemoryRouter, useLocation } from 'react-router';

const SearchProbe: FC = () => <span data-testid="search">{useLocation().search}</span>;

const renderRecord = (
  row: Record<string, unknown>,
  outputHeading = 'Replaced',
  initialEntry = '/'
) =>
  render(
    <MemoryRouter initialEntries={[initialEntry]}>
      <AnonymizerRecordView
        outputHeading={outputHeading}
        record={buildAnonymizerRecord(row, 'biography')}
      />
      <SearchProbe />
    </MemoryRouter>
  );

describe('AnonymizerRecordView', () => {
  it('shows rewrite metrics, with Unavailable for missing values', () => {
    render(
      <MemoryRouter>
        <AnonymizerRecordView
          outputHeading="Rewritten"
          record={buildAnonymizerRecord(traceRow, 'biography')}
          rewriteMetrics={{
            utilityScore: 0.75,
            leakageMass: null,
            weightedLeakageRate: 0.1,
            anyHighLeaked: false,
            needsHumanReview: null,
          }}
        />
      </MemoryRouter>
    );

    expect(screen.getByText('Rewrite Metrics')).toBeInTheDocument();
    expect(screen.getByText('0.75')).toBeInTheDocument();
    expect(screen.getByText('No')).toBeInTheDocument();
    expect(screen.getAllByText('Unavailable')).toHaveLength(2);
  });

  it('shows each evaluation check with its verdict and judge agreement', async () => {
    render(
      <MemoryRouter>
        <AnonymizerRecordView
          evaluation={readRecordEvaluation(substituteEvaluationRow, false)}
          outputHeading="Replaced"
          record={buildAnonymizerRecord(substituteEvaluationRow, 'biography')}
        />
      </MemoryRouter>
    );

    expect(screen.getByText('Evaluation')).toBeInTheDocument();
    expect(screen.getByText('1/2 (50%)')).toBeInTheDocument();
    expect(screen.getByText('Partially Satisfied')).toBeInTheDocument();
    expect(screen.getByText('Judge agreement 1/2')).toBeInTheDocument();
    expect(screen.getAllByText('Not Satisfied')).toHaveLength(2);

    await userEvent.click(screen.getByText('Relation checks (1)'));
    const relationRow = screen.getByRole('row', { name: /first_name <-> age/ });
    expect(within(relationRow).getByText('Fail')).toBeInTheDocument();
    expect(within(relationRow).getByText('Ages drift.')).toBeInTheDocument();
    expect(within(relationRow).getByText('Bobby -> Teddy, 40 -> 45')).toBeInTheDocument();
  });

  it('shows Rewrite coverage and detection as scores, not verdicts', () => {
    render(
      <MemoryRouter>
        <AnonymizerRecordView
          evaluation={readRecordEvaluation(rewriteEvaluationRow, true)}
          outputHeading="Rewritten"
          record={buildAnonymizerRecord(rewriteEvaluationRow, 'biography')}
        />
      </MemoryRouter>
    );

    expect(screen.getAllByText('0.50')).toHaveLength(2);
    expect(screen.getByText('1/2 (50%)')).toBeInTheDocument();
    expect(screen.queryByText('Not Satisfied')).not.toBeInTheDocument();
  });

  it('shows how each entity was protected on a Rewrite record', () => {
    renderRecord(rewriteEvaluationRow);

    const nameRow = screen.getByRole('row', { name: /Names the person/ });
    expect(within(nameRow).getByText('High')).toBeInTheDocument();
    expect(within(nameRow).getByText('Replace')).toBeInTheDocument();
    const ageRow = screen.getByRole('row', { name: /Common age/ });
    expect(within(ageRow).getByText('Leave As Is')).toBeInTheDocument();
  });

  it('omits entity disposition when the record has none', () => {
    renderRecord(traceRow);

    expect(screen.queryByText('Entity Disposition')).not.toBeInTheDocument();
  });

  it('shows Rewrite judge scores', () => {
    render(
      <MemoryRouter>
        <AnonymizerRecordView
          evaluation={readRecordEvaluation(rewriteEvaluationRow, true)}
          outputHeading="Rewritten"
          record={buildAnonymizerRecord(rewriteEvaluationRow, 'biography')}
        />
      </MemoryRouter>
    );

    expect(screen.getByText('Judge reasoning')).toBeInTheDocument();
    for (const text of ['Privacy', 'High', 'Medium', 'Low', 'No identifiers remain.']) {
      expect(screen.getAllByText(text).length).toBeGreaterThan(0);
    }
  });

  it('shows the judge as unavailable when it wrote no scores', () => {
    render(
      <MemoryRouter>
        <AnonymizerRecordView
          evaluation={readRecordEvaluation(
            { ...rewriteEvaluationRow, judge_evaluation: null },
            true
          )}
          outputHeading="Rewritten"
          record={buildAnonymizerRecord(rewriteEvaluationRow, 'biography')}
        />
      </MemoryRouter>
    );

    expect(screen.getByText('Judge')).toBeInTheDocument();
    expect(screen.getByText('Unavailable')).toBeInTheDocument();
    expect(screen.queryByText('Judge reasoning')).not.toBeInTheDocument();
  });

  it('omits the evaluation section on a run record', () => {
    renderRecord(traceRow);

    expect(screen.queryByText('Evaluation')).not.toBeInTheDocument();
  });

  it('omits rewrite metrics when none are given', () => {
    renderRecord(traceRow);

    expect(screen.queryByText('Rewrite Metrics')).not.toBeInTheDocument();
  });

  it('tags detected entities in both columns', () => {
    renderRecord(traceRow);

    expect(screen.getAllByText('Original').length).toBeGreaterThan(0);
    expect(screen.getByText('Replaced')).toBeInTheDocument();
    expect(screen.getAllByText('Bobby').length).toBeGreaterThan(0);
    expect(screen.getAllByText('first_name').length).toBeGreaterThan(0);
    expect(screen.getAllByText('45').length).toBeGreaterThan(0);
  });

  it('lists every replacement in the map', () => {
    renderRecord(traceRow);

    expect(screen.getByText('Replacement Map')).toBeInTheDocument();
    expect(screen.getAllByText('Teddy').length).toBeGreaterThan(0);
    expect(screen.getAllByText('age').length).toBeGreaterThan(0);
  });

  it('uses the caller heading for the output column', () => {
    renderRecord(traceRow, 'Rewritten');

    expect(screen.getByText('Rewritten')).toBeInTheDocument();
  });

  it('ignores the page search param and leaves it untouched for other tables on the route', async () => {
    renderRecord(traceRow, 'Replaced', '/?page=3');

    expect(screen.getAllByText('Teddy').length).toBeGreaterThan(0);
    expect(screen.queryByText('No Entries Found')).not.toBeInTheDocument();
    await waitFor(() => expect(screen.getByTestId('search').textContent).toBe('?page=3'));
  });

  it('explains when nothing was replaced', () => {
    renderRecord({ biography: 'Nothing sensitive here.', biography_replaced: '' });

    expect(screen.getByText('No entities were replaced in this record.')).toBeInTheDocument();
    expect(screen.getByText('No output was produced for this record.')).toBeInTheDocument();
  });
});
