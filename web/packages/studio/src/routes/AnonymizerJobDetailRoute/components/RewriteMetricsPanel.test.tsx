// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { RewriteMetricsPanel } from '@studio/routes/AnonymizerJobDetailRoute/components/RewriteMetricsPanel';
import { render, screen } from '@studio/tests/util/render';

const fileContent = vi.hoisted(() => ({
  data: undefined as string | undefined,
  error: null as Error | null,
  requestedPath: '',
}));

vi.mock('@studio/api/datasets/useDatasetFileContent', () => ({
  useDatasetFileContent: ({ path }: { path: string }) => {
    fileContent.requestedPath = path;
    return { data: fileContent.data, isLoading: false, error: fileContent.error };
  },
}));

const jsonl = (...rows: object[]) => rows.map((row) => JSON.stringify(row)).join('\n');

const tileValue = (label: string) =>
  screen.getByText(label).closest('[data-testid="stat-tile-surface"]')?.textContent;

describe('RewriteMetricsPanel', () => {
  beforeEach(() => {
    fileContent.data = undefined;
    fileContent.error = null;
  });

  it('summarizes every record of the result dataset', () => {
    fileContent.data = jsonl(
      { utility_score: 0.8, leakage_mass: 1, any_high_leaked: true, needs_human_review: true },
      { utility_score: 0.4, leakage_mass: 3, any_high_leaked: false, needs_human_review: false },
      { utility_score: 0.6, leakage_mass: 2, any_high_leaked: false, needs_human_review: true }
    );

    render(<RewriteMetricsPanel workspace="default" artifactUrl="default/job#results/artifacts" />);

    expect(fileContent.requestedPath).toBe('results/artifacts/dataset.parquet');
    expect(tileValue('Records')).toContain('3');
    expect(tileValue('Needs review')).toContain('2');
    expect(tileValue('High leaks')).toContain('1');
    expect(tileValue('Avg utility')).toContain('0.60');
    expect(tileValue('Median utility')).toContain('0.60');
    expect(tileValue('Avg leakage mass')).toContain('2.00');
  });

  it('shows Unavailable rather than zero when the metrics are missing', () => {
    fileContent.data = jsonl({ text: 'a' }, { text: 'b' });

    render(<RewriteMetricsPanel workspace="default" artifactUrl="default/job#results/artifacts" />);

    expect(tileValue('Records')).toContain('2');
    expect(tileValue('Needs review')).toContain('Unavailable');
    expect(tileValue('Avg utility')).toContain('Unavailable');
  });

  it('reports a load failure', () => {
    fileContent.error = new Error('boom');

    render(<RewriteMetricsPanel workspace="default" artifactUrl="default/job#results/artifacts" />);

    expect(screen.getByText('Could not load the rewrite metrics.')).toBeInTheDocument();
  });
});
