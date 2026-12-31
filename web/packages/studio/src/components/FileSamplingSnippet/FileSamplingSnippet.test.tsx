// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { FileSampleMethod } from '@nemo/common/src/utils/sampleTextLines';
import {
  FileSamplingSnippet,
  type FileSamplingSnippetProps,
} from '@studio/components/FileSamplingSnippet/FileSamplingSnippet';
import { render } from '@studio/tests/util/render';
import { screen } from '@testing-library/react';

let mockContent: string;

vi.mock('@studio/api/datasets/useDatasetFileContent', () => ({
  useDatasetFileContent: () => ({ data: mockContent, isLoading: false, isError: false }),
}));

const CSV = 'id,review\n1,"great\nmovie"\n2,fine\n3,last one\n';

const renderSnippet = (
  sampleMethod: FileSampleMethod,
  props: Partial<FileSamplingSnippetProps> = {}
) => {
  const onSampledContentChange = vi.fn();
  render(
    <FileSamplingSnippet
      workspace="default"
      filesetName="ds"
      filePath="data.csv"
      maxSampleRows={1}
      sampleMethod={sampleMethod}
      onSampledContentChange={onSampledContentChange}
      displayMode="table"
      {...props}
    />
  );
  return { onSampledContentChange };
};

describe('FileSamplingSnippet', () => {
  beforeEach(() => {
    mockContent = CSV;
  });

  it('keeps CSV column headers when sampling from the tail', () => {
    const { onSampledContentChange } = renderSnippet('tail', { recordFormat: 'csv' });

    expect(screen.getByRole('columnheader', { name: /^id/ })).toBeInTheDocument();
    expect(screen.getByRole('columnheader', { name: /^review/ })).toBeInTheDocument();
    expect(screen.getByText('last one')).toBeInTheDocument();
    expect(onSampledContentChange).toHaveBeenLastCalledWith('{"id":"3","review":"last one"}');
  });

  it('keeps a quoted multi-line CSV cell in one row', () => {
    renderSnippet('head', { recordFormat: 'csv' });

    expect(screen.getByText(/great\s+movie/)).toBeInTheDocument();
    expect(screen.queryByText('fine')).toBeNull();
  });

  it('samples a pretty-printed JSON array by element', () => {
    mockContent = JSON.stringify([{ name: 'first' }, { name: 'second' }], null, 2);
    renderSnippet('tail', { filePath: 'data.json', recordFormat: 'json' });

    expect(screen.getByRole('columnheader', { name: /^name/ })).toBeInTheDocument();
    expect(screen.getByText('second')).toBeInTheDocument();
  });

  it('falls back to lines when a .json file holds JSONL', () => {
    mockContent = '{"name":"first"}\n{"name":"second"}\n';
    renderSnippet('tail', { filePath: 'data.json', recordFormat: 'json' });

    expect(screen.getByText('second')).toBeInTheDocument();
  });

  it('samples lines when no record format is given', () => {
    mockContent = '{"name":"first"}\n{"name":"second"}\n';
    const { onSampledContentChange } = renderSnippet('head', { filePath: 'data.jsonl' });

    expect(screen.getByText('first')).toBeInTheDocument();
    expect(onSampledContentChange).toHaveBeenLastCalledWith('{"name":"first"}');
  });
});
