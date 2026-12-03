// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { DownloadFilesetFile } from '@nemo/common/src/api/filesets/filesetPages';
import { FilesetFilePreview } from '@nemo/common/src/components/FilesetPicker/FilesetFilePreview';
import { FilesetFilePreviewCore } from '@nemo/common/src/components/FilesetPicker/FilesetFilePreviewCore';
import {
  capPreviewText,
  PARQUET_PREVIEW_MAX_ROWS,
  readFilePreview,
} from '@nemo/common/src/components/FilesetPicker/readFilePreview';
import { FILE_PREVIEW_MAX_BYTES, fetchFileContent } from '@nemo/common/src/utils/fileContent';
import { parquetRowCount, readParquetObjects } from '@nemo/common/src/utils/parseRecords';
import { filesDownloadFile } from '@nemo/sdk/generated/platform/files';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import type { ReactNode } from 'react';

vi.mock('@nemo/common/src/utils/parseRecords', () => ({
  readParquetObjects: vi.fn(),
  parquetRowCount: vi.fn(),
}));
vi.mock('@nemo/common/src/utils/fileContent', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@nemo/common/src/utils/fileContent')>()),
  fetchFileContent: vi.fn(),
}));
vi.mock('@nemo/sdk/generated/platform/files', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@nemo/sdk/generated/platform/files')>()),
  filesDownloadFile: vi.fn(),
}));

const renderWithQueryClient = (ui: ReactNode) => {
  render(
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      {ui}
    </QueryClientProvider>
  );
};

const renderPreview = (
  filePath: string | null,
  downloadFile: DownloadFilesetFile,
  onClose = vi.fn()
) => {
  renderWithQueryClient(
    <FilesetFilePreviewCore
      workspace="default"
      filesetName="chat"
      filePath={filePath}
      onClose={onClose}
      downloadFile={downloadFile}
    />
  );
};

describe('FilesetFilePreviewCore', () => {
  it('stays closed without a file', () => {
    const downloadFile = vi.fn<DownloadFilesetFile>();
    renderPreview(null, downloadFile);

    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(downloadFile).not.toHaveBeenCalled();
  });

  it('downloads and shows the file, then closes on request', async () => {
    const downloadFile = vi.fn<DownloadFilesetFile>().mockResolvedValue(new Blob(['hello world']));
    const onClose = vi.fn();
    renderPreview('notes.txt', downloadFile, onClose);

    expect(screen.getByText('default/chat/notes.txt')).toBeInTheDocument();
    expect(downloadFile).toHaveBeenCalledWith(
      'default',
      'chat',
      'notes.txt',
      expect.any(AbortSignal)
    );
    await userEvent.click(screen.getByRole('button', { name: /close/i }));
    expect(onClose).toHaveBeenCalled();
  });

  it('skips the download for binary files', () => {
    const downloadFile = vi.fn<DownloadFilesetFile>();
    renderPreview('weights.safetensors', downloadFile);

    expect(screen.getByText("Preview isn't available for binary files.")).toBeInTheDocument();
    expect(downloadFile).not.toHaveBeenCalled();
  });

  it('shows the binary message when the downloaded content is binary', async () => {
    const downloadFile = vi.fn<DownloadFilesetFile>().mockResolvedValue(new Blob(['\0\0']));
    renderPreview('model.gguf', downloadFile);

    expect(
      await screen.findByText("Preview isn't available for binary files.")
    ).toBeInTheDocument();
  });

  it('shows download failures', async () => {
    const downloadFile = vi.fn<DownloadFilesetFile>().mockRejectedValue(new Error('Forbidden'));
    renderPreview('notes.txt', downloadFile);

    expect(await screen.findByText('Error: Forbidden')).toBeInTheDocument();
  });
});

describe('readFilePreview', () => {
  it('cuts a capped download at the last full line', async () => {
    const line = `${'x'.repeat(99)}\n`;
    const blob = new Blob([line.repeat(FILE_PREVIEW_MAX_BYTES / 100 + 10)]);

    const preview = await readFilePreview(blob, 'train.jsonl');

    expect(preview).toEqual({ text: line.repeat(Math.floor(FILE_PREVIEW_MAX_BYTES / 100)) });
  });

  it('keeps a file of exactly the cap whole, last line included', async () => {
    const content = `${'x'.repeat(FILE_PREVIEW_MAX_BYTES - 2)}\ny`;

    expect(await readFilePreview(new Blob([content]), 'train.jsonl')).toEqual({ text: content });
  });

  it('drops a character split by the cap when there is no line to cut at', async () => {
    const blob = new Blob([`${'x'.repeat(FILE_PREVIEW_MAX_BYTES - 1)}é`]);

    const preview = await readFilePreview(blob, 'one-line.json');

    expect(preview).toEqual({ text: 'x'.repeat(FILE_PREVIEW_MAX_BYTES - 1) });
  });

  it('reads the first parquet rows, caps their JSONL, and counts every row', async () => {
    const row = { text: 'x'.repeat(1000) };
    vi.mocked(readParquetObjects).mockResolvedValue(Array.from({ length: 600 }, () => row));
    vi.mocked(parquetRowCount).mockResolvedValue(25_000);
    const blob = new Blob(['PAR1']);

    const preview = await readFilePreview(blob, 'train.parquet');

    expect(readParquetObjects).toHaveBeenCalledWith(blob, { rowEnd: PARQUET_PREVIEW_MAX_ROWS });
    const line = `${JSON.stringify(row)}\n`;
    expect(preview).toEqual({
      text: line.repeat(Math.floor(FILE_PREVIEW_MAX_BYTES / line.length)),
      totalRows: 25_000,
    });
  });

  it('caps text with capPreviewText the same way', () => {
    const line = `${'x'.repeat(99)}\n`;

    expect(capPreviewText(line)).toBe(line);
    expect(capPreviewText(line.repeat(FILE_PREVIEW_MAX_BYTES / 100 + 10))).toBe(
      line.repeat(Math.floor(FILE_PREVIEW_MAX_BYTES / 100))
    );
  });

  it('caps text by UTF-8 bytes, not characters', () => {
    const line = `${'é'.repeat(99)}\n`;
    const text = line.repeat(FILE_PREVIEW_MAX_BYTES / 100);

    const capped = capPreviewText(text);

    expect(new TextEncoder().encode(capped).length).toBeLessThanOrEqual(FILE_PREVIEW_MAX_BYTES);
    expect(capped.endsWith('\n')).toBe(true);
  });

  it('drops a character split by the byte cap when there is no line to cut at', () => {
    expect(capPreviewText(`${'x'.repeat(FILE_PREVIEW_MAX_BYTES - 1)}é`)).toBe(
      'x'.repeat(FILE_PREVIEW_MAX_BYTES - 1)
    );
  });

  it('returns null for binary content behind a text extension', async () => {
    expect(await readFilePreview(new Blob(['GGUF\0\0\0']), 'model.gguf')).toBeNull();
  });
});

describe('FilesetFilePreview', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  const renderStudioPreview = (filePath: string) => {
    renderWithQueryClient(
      <FilesetFilePreview
        workspace="default"
        filesetName="chat"
        filePath={filePath}
        onClose={vi.fn()}
      />
    );
  };

  it('loads text files through the shared file loader', async () => {
    vi.mocked(fetchFileContent).mockReturnValue(new Promise(() => {}));
    renderStudioPreview('notes.txt');

    await waitFor(() =>
      expect(fetchFileContent).toHaveBeenCalledWith({
        workspace: 'default',
        name: 'chat',
        path: 'notes.txt',
      })
    );
    expect(filesDownloadFile).not.toHaveBeenCalled();
  });

  it('downloads parquet whole for its row count', async () => {
    vi.mocked(filesDownloadFile).mockReturnValue(new Promise(() => {}));
    renderStudioPreview('train.parquet');

    await waitFor(() =>
      expect(filesDownloadFile).toHaveBeenCalledWith(
        'default',
        'chat',
        'train.parquet',
        expect.any(AbortSignal)
      )
    );
    expect(fetchFileContent).not.toHaveBeenCalled();
  });

  it('shows the binary message when the content is binary', async () => {
    vi.mocked(fetchFileContent).mockResolvedValue('GGUF\0\0');
    renderStudioPreview('model.gguf');

    expect(
      await screen.findByText("Preview isn't available for binary files.")
    ).toBeInTheDocument();
  });
});
