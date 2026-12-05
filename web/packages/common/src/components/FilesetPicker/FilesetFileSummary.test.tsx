// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type {
  DownloadFilesetFile,
  ListFilesetFiles,
} from '@nemo/common/src/api/filesets/filesetPages';
import { FilesetFileSummaryCore } from '@nemo/common/src/components/FilesetPicker/FilesetFileSummaryCore';
import type {
  AssignFilesetFiles,
  FilesetFileSection,
} from '@nemo/common/src/components/FilesetPicker/types';
import { ToastProvider } from '@nemo/common/src/providers/toast/ToastProvider';
import { parquetRowCount, readParquetObjects } from '@nemo/common/src/utils/parseRecords';
import type { FilesetFileOutput } from '@nemo/sdk/generated/platform/schema';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

vi.mock('@nemo/common/src/utils/parseRecords', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@nemo/common/src/utils/parseRecords')>()),
  readParquetObjects: vi.fn(),
  parquetRowCount: vi.fn(),
}));

const SECTIONS: FilesetFileSection[] = [
  { id: 'training', label: 'Training data', required: true, showSampleCount: true },
  { id: 'validation', label: 'Validation data', required: false, showSampleCount: true },
];

const assignByName: AssignFilesetFiles = (files) => ({
  training: files.filter((file) => file.path.startsWith('train')),
  validation: files.filter((file) => file.path.startsWith('validation')),
});

const CONTENT: Record<string, string> = {
  'train.jsonl': '{"a":1}\n{"a":2}\n{"a":3}\n',
  'validation.jsonl': '{"a":1}\n',
};

const listed = (path: string, size = new Blob([CONTENT[path] ?? '']).size): FilesetFileOutput => ({
  path,
  size,
  file_ref: path,
  file_url: path,
});

const renderSummary = ({
  files,
  assignFiles = assignByName,
  sections = SECTIONS,
  listFilesetFiles = vi.fn<ListFilesetFiles>().mockResolvedValue({ data: files }),
  downloadFile = vi
    .fn<DownloadFilesetFile>()
    .mockImplementation(async (_workspace, _name, path) => new Blob([CONTENT[path] ?? ''])),
}: {
  files: FilesetFileOutput[];
  assignFiles?: AssignFilesetFiles;
  sections?: FilesetFileSection[];
  listFilesetFiles?: ListFilesetFiles;
  downloadFile?: DownloadFilesetFile;
}) => {
  render(
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      <FilesetFileSummaryCore
        workspace="default"
        filesetName="chat"
        sections={sections}
        assignFiles={assignFiles}
        listFilesetFiles={listFilesetFiles}
        downloadFilePreview={downloadFile}
      />
    </QueryClientProvider>,
    { wrapper: ToastProvider }
  );
  return { downloadFile };
};

describe('FilesetFileSummaryCore', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('closes the preview when the fileset changes', async () => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const summary = (filesetName: string) => (
      <QueryClientProvider client={queryClient}>
        <FilesetFileSummaryCore
          workspace="default"
          filesetName={filesetName}
          sections={SECTIONS}
          assignFiles={assignByName}
          listFilesetFiles={vi
            .fn<ListFilesetFiles>()
            .mockResolvedValue({ data: [listed('train.jsonl')] })}
          downloadFilePreview={vi.fn<DownloadFilesetFile>().mockResolvedValue(new Blob(['{}\n']))}
        />
      </QueryClientProvider>
    );
    const { rerender } = render(summary('chat'), { wrapper: ToastProvider });
    await userEvent.click(await screen.findByRole('button', { name: 'Preview train.jsonl' }));
    expect(screen.getByText('default/chat/train.jsonl')).toBeInTheDocument();

    rerender(summary('other'));

    await screen.findByRole('list', { name: 'Training data files in other' });
    expect(screen.queryByText(/default\/(chat|other)\/train\.jsonl/)).not.toBeInTheDocument();
  });

  it('lists the files assigned to each section with their sample counts', async () => {
    renderSummary({
      files: [listed('validation.jsonl'), listed('train.jsonl'), listed('README.md', 10)],
    });

    const training = await screen.findByRole('list', { name: 'Training data files in chat' });
    expect(await within(training).findByText('3 samples')).toBeInTheDocument();
    const validation = screen.getByRole('list', { name: 'Validation data files in chat' });
    expect(await within(validation).findByText('1 sample')).toBeInTheDocument();
    expect(screen.getByText('Validation data (optional)')).toBeInTheDocument();
    expect(screen.queryByText('README.md')).not.toBeInTheDocument();
  });

  it('keeps the order assignFiles returns', async () => {
    renderSummary({
      files: [listed('a.jsonl', 1), listed('b.jsonl', 1)],
      sections: [{ id: 'data', label: 'Data', required: true }],
      assignFiles: (files) => ({ data: [...files].reverse() }),
    });

    const rows = within(await screen.findByRole('list')).getAllByRole('listitem');
    expect(rows.map((row) => row.textContent)).toEqual(['b.jsonl', 'a.jsonl']);
  });

  it('estimates the count when the preview is shorter than the file', async () => {
    const preview = CONTENT['train.jsonl'];
    renderSummary({ files: [listed('train.jsonl', new Blob([preview]).size * 10)] });

    const count = await screen.findByText('~30 samples');
    expect(count).toHaveAttribute('title', 'Estimated from the start of the file');
  });

  it('reads the parquet row count from the file', async () => {
    vi.mocked(readParquetObjects).mockResolvedValue([{ a: 1 }]);
    vi.mocked(parquetRowCount).mockResolvedValue(5_000);
    renderSummary({
      files: [listed('train.parquet', 4_096)],
      assignFiles: (files) => ({ training: files }),
    });

    expect(await screen.findByText('5,000 samples')).toBeInTheDocument();
  });

  it('shows an unknown count for binary files without downloading them', async () => {
    const { downloadFile } = renderSummary({
      files: [listed('train.bin', 4_096)],
      assignFiles: (files) => ({ training: files }),
    });

    expect(await screen.findByText('— samples')).toHaveAttribute('title', 'Unknown sample count');
    expect(downloadFile).not.toHaveBeenCalled();
  });

  it('flags a missing required section and shows the optional empty message', async () => {
    renderSummary({
      files: [],
      sections: [
        SECTIONS[0],
        { ...SECTIONS[1], emptyMessage: 'None found. Customizer holds out 10%.' },
      ],
    });

    expect(await screen.findByText('No training data found')).toBeInTheDocument();
    expect(screen.getByText('None found. Customizer holds out 10%.')).toBeInTheDocument();
    expect(screen.queryByRole('list')).not.toBeInTheDocument();
  });

  it('shows only the heading of an empty optional section by default', async () => {
    renderSummary({ files: [listed('train.jsonl')] });

    expect(await screen.findByText('Validation data (optional)')).toBeInTheDocument();
    expect(screen.queryByText(/No validation data/)).not.toBeInTheDocument();
  });

  it('reports a listing failure', async () => {
    renderSummary({
      files: [],
      listFilesetFiles: vi.fn<ListFilesetFiles>().mockRejectedValue(new Error('Forbidden')),
    });

    expect(await screen.findByRole('alert')).toHaveTextContent("Couldn't list the files in chat.");
  });

  it('opens the preview of a file and closes it', async () => {
    renderSummary({ files: [listed('train.jsonl')] });

    await userEvent.click(await screen.findByRole('button', { name: 'Preview train.jsonl' }));
    expect(screen.getByText('default/chat/train.jsonl')).toBeInTheDocument();

    await userEvent.click(screen.getByRole('button', { name: /close/i }));
    expect(screen.queryByText('default/chat/train.jsonl')).not.toBeInTheDocument();
  });
});
