// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { RewriteMetricsPanel } from '@studio/routes/AnonymizerJobDetailRoute/components/RewriteMetricsPanel';
import { render, screen } from '@studio/tests/util/render';

const parquet = vi.hoisted(() => ({
  rows: [] as Record<string, unknown>[],
  error: null as Error | null,
  downloadFile: vi.fn(),
  readObjects: vi.fn(),
}));

vi.mock('@nemo/sdk/generated/platform/files', () => ({
  filesDownloadFile: (...args: unknown[]) => {
    parquet.downloadFile(...args);
    if (parquet.error) {
      return Promise.reject(parquet.error);
    }
    return Promise.resolve(new Blob());
  },
}));

vi.mock('@nemo/common/src/utils/parseRecords', () => ({
  readParquetObjects: (...args: unknown[]) => {
    parquet.readObjects(...args);
    return Promise.resolve(parquet.rows);
  },
}));

const tileValue = (label: string) =>
  screen.getByText(label).closest('[data-testid="stat-tile-surface"]')?.textContent;

describe('RewriteMetricsPanel', () => {
  beforeEach(() => {
    parquet.rows = [];
    parquet.error = null;
    parquet.downloadFile.mockClear();
    parquet.readObjects.mockClear();
  });

  it('summarizes every record of the result dataset', async () => {
    parquet.rows = [
      { utility_score: 0.8, leakage_mass: 1, any_high_leaked: true, needs_human_review: true },
      { utility_score: 0.4, leakage_mass: 3, any_high_leaked: false, needs_human_review: false },
      { utility_score: 0.6, leakage_mass: 2, any_high_leaked: false, needs_human_review: true },
    ];

    render(<RewriteMetricsPanel workspace="default" artifactUrl="default/job#results/artifacts" />);

    expect(await screen.findByText('Records')).toBeInTheDocument();
    expect(parquet.downloadFile).toHaveBeenCalledWith(
      'default',
      'job',
      'results/artifacts/dataset.parquet',
      expect.anything()
    );
    expect(tileValue('Records')).toContain('3');
    expect(tileValue('Needs review')).toContain('2');
    expect(tileValue('High leak')).toContain('1');
    expect(tileValue('Avg utility')).toContain('0.60');
    expect(tileValue('Median utility')).toContain('0.60');
    expect(tileValue('Avg leakage mass')).toContain('2.00');
  });

  it('decodes only the metric columns', async () => {
    parquet.rows = [{ utility_score: 0.5 }];

    render(<RewriteMetricsPanel workspace="default" artifactUrl="default/job#results/artifacts" />);

    await screen.findByText('Records');
    expect(parquet.readObjects).toHaveBeenCalledWith(expect.anything(), {
      columns: [
        'utility_score',
        'leakage_mass',
        'weighted_leakage_rate',
        'any_high_leaked',
        'needs_human_review',
      ],
    });
  });

  it('shows Unavailable rather than zero when the metrics are missing', async () => {
    parquet.rows = [{}, {}];

    render(<RewriteMetricsPanel workspace="default" artifactUrl="default/job#results/artifacts" />);

    await screen.findByText('Records');
    expect(tileValue('Records')).toContain('2');
    expect(tileValue('Needs review')).toContain('Unavailable');
    expect(tileValue('Avg utility')).toContain('Unavailable');
  });

  it('reports a load failure', async () => {
    parquet.error = new Error('boom');

    render(<RewriteMetricsPanel workspace="default" artifactUrl="default/job#results/artifacts" />);

    expect(await screen.findByText('Could not load the rewrite metrics.')).toBeInTheDocument();
  });
});
