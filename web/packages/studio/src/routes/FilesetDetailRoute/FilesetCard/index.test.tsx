// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { FilesetFileOutput, FilesetOutput } from '@nemo/sdk/generated/platform/schema';
import { FilesetPurpose } from '@nemo/sdk/generated/platform/schema/FilesetPurpose';
import { FilesetCard } from '@studio/routes/FilesetDetailRoute/FilesetCard';
import { render } from '@studio/tests/util/render';
import { screen } from '@testing-library/react';

const README = '---\nlicense: mit\n---\n# Hello dataset\n';

vi.mock('@studio/api/datasets/useDatasetFileContent', () => ({
  useDatasetFileContent: ({ enabled }: { enabled: boolean }) => ({
    data: enabled ? README : undefined,
    isLoading: false,
    isError: false,
  }),
}));

vi.mock('@nemo/sdk/generated/platform/models', () => ({
  useModelsListModels: () => ({ data: { data: [] } }),
}));

// The sample panel has its own spec; stub it so this one only checks placement.
vi.mock('@studio/routes/FilesetDetailRoute/FilesetCard/DatasetSamplePanel', () => ({
  DatasetSamplePanel: () => <div data-testid="dataset-sample-panel" />,
}));

vi.mock('@nemo/common/src/components/MarkdownContent', () => ({
  MarkdownContent: ({ content }: { content: string }) => (
    <div data-testid="mock-markdown">{content}</div>
  ),
}));

const file = (path: string): FilesetFileOutput =>
  ({ path, file_ref: path, file_url: path, size: 1 }) as FilesetFileOutput;

const makeFileset = (purpose: FilesetPurpose): FilesetOutput =>
  ({
    name: 'ds',
    workspace: 'default',
    purpose,
    storage: { type: 'internal' },
    metadata: {},
  }) as unknown as FilesetOutput;

const renderCard = (purpose: FilesetPurpose, files: FilesetFileOutput[]) =>
  render(
    <FilesetCard
      workspace="default"
      filesetName="ds"
      fileset={makeFileset(purpose)}
      files={files}
      isFilesError={false}
    />
  );

/** True when `a` comes before `b` in document order. */
const precedes = (a: HTMLElement, b: HTMLElement): boolean =>
  Boolean(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);

describe('FilesetCard', () => {
  it('stacks a dataset as details, then sample, then README', () => {
    renderCard(FilesetPurpose.dataset, [file('README.md'), file('data.jsonl')]);

    const details = screen.getByTestId('fileset-metadata-panel');
    const sample = screen.getByTestId('dataset-sample-panel');
    const readme = screen.getByTestId('fileset-card-readme');

    expect(precedes(details, sample)).toBe(true);
    expect(precedes(sample, readme)).toBe(true);
    expect(readme).toHaveTextContent('# Hello dataset');
    // README frontmatter still feeds the details panel.
    expect(details).toHaveTextContent('mit');
  });

  it('keeps the same order for a dataset with no README and omits the README section', () => {
    renderCard(FilesetPurpose.dataset, [file('data.jsonl')]);

    const details = screen.getByTestId('fileset-metadata-panel');
    const sample = screen.getByTestId('dataset-sample-panel');

    expect(precedes(details, sample)).toBe(true);
    expect(screen.queryByTestId('fileset-card-readme')).toBeNull();
  });

  it('keeps the README beside the details panel for a model, with no data sample', () => {
    renderCard(FilesetPurpose.model, [file('README.md')]);

    expect(screen.getByTestId('mock-markdown')).toBeInTheDocument();
    expect(screen.getByTestId('fileset-metadata-panel')).toBeInTheDocument();
    expect(screen.queryByTestId('dataset-sample-panel')).toBeNull();
    expect(screen.queryByTestId('fileset-card-readme')).toBeNull();
  });
});
