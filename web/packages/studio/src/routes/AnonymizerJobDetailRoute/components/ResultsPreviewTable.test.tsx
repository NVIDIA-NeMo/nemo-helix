// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ResultsPreviewTable } from '@studio/routes/AnonymizerJobDetailRoute/components/ResultsPreviewTable';
import { fireEvent, render, renderRoute, screen, within } from '@studio/tests/util/render';

const rows = [
  {
    text: 'Alice record',
    text_rewritten: 'A record',
    utility_score: 0.9,
    leakage_mass: 0,
    weighted_leakage_rate: 0,
    any_high_leaked: false,
    needs_human_review: false,
  },
  {
    text: 'Bob record',
    text_rewritten: 'B record',
    utility_score: 0.4,
    leakage_mass: 2.5,
    weighted_leakage_rate: 0.3,
    any_high_leaked: true,
    needs_human_review: true,
  },
  {
    text: 'Carol record',
    text_rewritten: 'C record',
    utility_score: null,
    leakage_mass: null,
    weighted_leakage_rate: null,
    any_high_leaked: null,
    needs_human_review: true,
  },
];

const filterChip = (name: string) => screen.getByRole('button', { name, pressed: false });

const recordTexts = () =>
  screen.getAllByText(/^(Alice|Bob|Carol) record$/).map((el) => el.textContent);

describe('ResultsPreviewTable', () => {
  it('shows rewrite metric columns with Unavailable for missing values', () => {
    render(<ResultsPreviewTable rows={rows} textColumn="text" isRewrite onRowClick={vi.fn()} />);

    expect(screen.getByRole('columnheader', { name: /^Utility/ })).toBeInTheDocument();
    expect(screen.getByRole('columnheader', { name: /^Needs review/ })).toBeInTheDocument();
    expect(screen.getByText('0.90')).toBeInTheDocument();
    expect(screen.getByText('2.50')).toBeInTheDocument();
    expect(screen.getAllByText('Unavailable')).toHaveLength(4);
  });

  it('hides rewrite metric columns and filters for replace jobs', () => {
    render(<ResultsPreviewTable rows={rows} textColumn="text" onRowClick={vi.fn()} />);

    expect(screen.queryByRole('columnheader', { name: /^Utility/ })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Needs review' })).not.toBeInTheDocument();
  });

  it('filters to records needing review and with a high leak', () => {
    render(<ResultsPreviewTable rows={rows} textColumn="text" isRewrite onRowClick={vi.fn()} />);

    fireEvent.click(filterChip('Needs review'));
    expect(recordTexts()).toEqual(['Bob record', 'Carol record']);

    fireEvent.click(filterChip('High leak'));
    expect(recordTexts()).toEqual(['Bob record']);
  });

  it('sorts by utility with unavailable values last', () => {
    renderRoute(
      <ResultsPreviewTable rows={rows} textColumn="text" isRewrite onRowClick={vi.fn()} />,
      { history: '/anonymizer/jobs/job?sort=-utilityScore' }
    );

    expect(recordTexts()).toEqual(['Alice record', 'Bob record', 'Carol record']);
  });

  it('sorts by a metric when its header is clicked', () => {
    renderRoute(
      <ResultsPreviewTable rows={rows} textColumn="text" isRewrite onRowClick={vi.fn()} />,
      { history: '/anonymizer/jobs/job' }
    );

    const leakageHeader = screen.getByRole('columnheader', { name: /^Leakage mass/ });
    fireEvent.click(within(leakageHeader).getByRole('button'));

    expect(recordTexts()).toEqual(['Bob record', 'Alice record', 'Carol record']);
  });

  it('reports the visible rows and position when a filtered row is selected', () => {
    const onRowClick = vi.fn();
    render(<ResultsPreviewTable rows={rows} textColumn="text" isRewrite onRowClick={onRowClick} />);

    fireEvent.click(filterChip('High leak'));
    fireEvent.click(screen.getByText('Bob record'));

    expect(onRowClick).toHaveBeenCalledWith([rows[1]], 0);
  });
});
