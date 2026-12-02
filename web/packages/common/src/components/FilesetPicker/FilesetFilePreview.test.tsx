// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { DownloadFilesetFile } from '@nemo/common/src/api/filesets/filesetPages';
import { downloadFilePreview } from '@nemo/common/src/components/FilesetPicker/downloadFilePreview';
import { FilesetFilePreviewCore } from '@nemo/common/src/components/FilesetPicker/FilesetFilePreviewCore';
import {
  PARQUET_PREVIEW_MAX_ROWS,
  readFilePreview,
} from '@nemo/common/src/components/FilesetPicker/readFilePreview';
import { FILE_PREVIEW_MAX_BYTES } from '@nemo/common/src/utils/filePreview';
import { readParquetObjects } from '@nemo/common/src/utils/parseRecords';
import { customFetch } from '@nemo/sdk/generated/fetchers/platform';
import { filesDownloadFile } from '@nemo/sdk/generated/platform/files';
import { platformFetch } from '@nemo/sdk/src/utils/platformRequest';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

vi.mock('@nemo/sdk/generated/platform/files', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@nemo/sdk/generated/platform/files')>()),
  filesDownloadFile: vi.fn(),
}));
vi.mock('@nemo/sdk/generated/fetchers/platform', () => ({ customFetch: vi.fn() }));
vi.mock('@nemo/common/src/utils/parseRecords', () => ({ readParquetObjects: vi.fn() }));
vi.mock('@nemo/sdk/src/utils/platformRequest', () => ({ platformFetch: vi.fn() }));

const renderPreview = (
  filePath: string | null,
  downloadFile: DownloadFilesetFile,
  onClose = vi.fn()
) => {
  render(
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      <FilesetFilePreviewCore
        workspace="default"
        filesetName="chat"
        filePath={filePath}
        onClose={onClose}
        downloadFile={downloadFile}
      />
    </QueryClientProvider>
  );
};

const headResponse = (size: number) =>
  new Response(null, { headers: { 'content-length': String(size) } });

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

    const text = await readFilePreview(blob, 'train.jsonl');

    expect(text).toBe(line.repeat(Math.floor(FILE_PREVIEW_MAX_BYTES / 100)));
  });

  it('keeps a file of exactly the cap whole, last line included', async () => {
    const content = `${'x'.repeat(FILE_PREVIEW_MAX_BYTES - 2)}\ny`;

    expect(await readFilePreview(new Blob([content]), 'train.jsonl')).toBe(content);
  });

  it('drops a character split by the cap when there is no line to cut at', async () => {
    const blob = new Blob([`${'x'.repeat(FILE_PREVIEW_MAX_BYTES - 1)}é`]);

    const text = await readFilePreview(blob, 'one-line.json');

    expect(text).toBe('x'.repeat(FILE_PREVIEW_MAX_BYTES - 1));
  });

  it('reads only the first parquet rows and caps their JSONL at the last full line', async () => {
    const row = { text: 'x'.repeat(1000) };
    vi.mocked(readParquetObjects).mockResolvedValue(Array.from({ length: 600 }, () => row));
    const blob = new Blob(['PAR1']);

    const text = await readFilePreview(blob, 'train.parquet');

    expect(readParquetObjects).toHaveBeenCalledWith(blob, { rowEnd: PARQUET_PREVIEW_MAX_ROWS });
    const line = `${JSON.stringify(row)}\n`;
    expect(text).toBe(line.repeat(Math.floor(FILE_PREVIEW_MAX_BYTES / line.length)));
  });

  it('returns null for binary content behind a text extension', async () => {
    expect(await readFilePreview(new Blob(['GGUF\0\0\0']), 'model.gguf')).toBeNull();
  });
});

describe('downloadFilePreview', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('downloads files up to the cap whole', async () => {
    vi.mocked(platformFetch).mockResolvedValue(headResponse(FILE_PREVIEW_MAX_BYTES));
    vi.mocked(filesDownloadFile).mockResolvedValue(new Blob(['small']));

    await downloadFilePreview('default', 'chat', 'train.jsonl');

    expect(filesDownloadFile).toHaveBeenCalledWith('default', 'chat', 'train.jsonl', undefined);
    expect(customFetch).not.toHaveBeenCalled();
  });

  it('requests only the first bytes of a larger file', async () => {
    vi.mocked(platformFetch).mockResolvedValue(headResponse(FILE_PREVIEW_MAX_BYTES + 1));
    vi.mocked(customFetch).mockResolvedValue(new Blob(['partial']));

    await downloadFilePreview('default', 'chat', 'train/part 1.jsonl');

    expect(platformFetch).toHaveBeenCalledWith(
      '/apis/files/v2/workspaces/default/filesets/chat/-/train%2Fpart%201.jsonl',
      { method: 'HEAD', signal: undefined }
    );
    expect(customFetch).toHaveBeenCalledWith(
      expect.objectContaining({
        headers: { Range: `bytes=0-${FILE_PREVIEW_MAX_BYTES}` },
      })
    );
    expect(filesDownloadFile).not.toHaveBeenCalled();
  });

  it('downloads parquet whole without a HEAD', async () => {
    vi.mocked(filesDownloadFile).mockResolvedValue(new Blob([]));

    await downloadFilePreview('default', 'chat', 'train.parquet');

    expect(platformFetch).not.toHaveBeenCalled();
    expect(filesDownloadFile).toHaveBeenCalled();
  });
});
