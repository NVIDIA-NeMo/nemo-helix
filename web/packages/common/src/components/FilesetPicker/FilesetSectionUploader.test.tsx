// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type {
  DownloadFilesetFile,
  ListFilesetFiles,
  UploadFilesetFile,
} from '@nemo/common/src/api/filesets/filesetPages';
import { FilesetFileSummaryCore } from '@nemo/common/src/components/FilesetPicker/FilesetFileSummaryCore';
import type {
  AssignFilesetFiles,
  FilesetFileSection,
} from '@nemo/common/src/components/FilesetPicker/types';
import { ToastProvider } from '@nemo/common/src/providers/toast/ToastProvider';
import type { FilesetFileOutput } from '@nemo/sdk/generated/platform/schema';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

const SECTIONS: FilesetFileSection[] = [
  {
    id: 'training',
    label: 'Training',
    required: true,
    upload: {
      destinationPath: (fileName) => `train/${fileName}`,
      acceptedFileExtensions: ['.jsonl'],
    },
  },
  {
    id: 'validation',
    label: 'Validation',
    required: false,
    upload: { destinationPath: () => 'validation.jsonl', multiple: false },
  },
];

const assignByName: AssignFilesetFiles = (files) => ({
  training: files.filter((file) => file.path.startsWith('train')),
  validation: files.filter((file) => file.path.startsWith('validation')),
});

const listed = (path: string): FilesetFileOutput => ({
  path,
  size: 1,
  file_ref: path,
  file_url: path,
});

const downloadFile = vi.fn<DownloadFilesetFile>().mockResolvedValue(new Blob(['{}\n']));

const renderSummary = ({
  files,
  uploadFile,
  onUploadingChange,
}: {
  files: FilesetFileOutput[];
  uploadFile?: UploadFilesetFile;
  onUploadingChange?: (uploading: boolean) => void;
}) => {
  const listing = [...files];
  const listFilesetFiles = vi
    .fn<ListFilesetFiles>()
    .mockImplementation(async () => ({ data: [...listing] }));
  const upload = vi
    .fn<UploadFilesetFile>()
    .mockImplementation(async (workspace, name, path, body, signal) => {
      const uploaded = await (uploadFile?.(workspace, name, path, body, signal) ?? listed(path));
      listing.push(uploaded);
      return uploaded;
    });
  render(
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      <FilesetFileSummaryCore
        workspace="default"
        filesetName="chat"
        sections={SECTIONS}
        assignFiles={assignByName}
        listFilesetFiles={listFilesetFiles}
        downloadFilePreview={downloadFile}
        uploadFile={upload}
        onUploadingChange={onUploadingChange}
      />
    </QueryClientProvider>,
    { wrapper: ToastProvider }
  );
  return { upload, listFilesetFiles };
};

const openUpload = async (label: string) => {
  await userEvent.click(await screen.findByRole('button', { name: `Upload ${label} files` }));
  return screen.getByLabelText(`Choose ${label} files`);
};

describe('FilesetSectionUploader', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('offers no upload without an upload function', async () => {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <FilesetFileSummaryCore
          workspace="default"
          filesetName="chat"
          sections={SECTIONS}
          assignFiles={assignByName}
          listFilesetFiles={vi.fn<ListFilesetFiles>().mockResolvedValue({ data: [] })}
          downloadFilePreview={downloadFile}
        />
      </QueryClientProvider>,
      { wrapper: ToastProvider }
    );

    expect(await screen.findByText('No training found')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /^Upload/ })).not.toBeInTheDocument();
  });

  it('uploads each file to its destination, lists it and closes the upload', async () => {
    const { upload } = renderSummary({ files: [] });

    await userEvent.upload(await openUpload('training'), [
      new File(['{}'], 'a.jsonl'),
      new File(['{}'], 'b.jsonl'),
    ]);

    expect(await screen.findByText('train/a.jsonl')).toBeInTheDocument();
    expect(await screen.findByText('train/b.jsonl')).toBeInTheDocument();
    expect(upload.mock.calls.map((call) => call[2])).toEqual(['train/a.jsonl', 'train/b.jsonl']);
    await waitFor(() =>
      expect(screen.queryByLabelText('Choose training files')).not.toBeInTheDocument()
    );
  });

  it('refuses another extension and an existing destination without uploading', async () => {
    const { upload } = renderSummary({ files: [listed('train/a.jsonl')] });

    await userEvent.upload(
      await openUpload('training'),
      [new File(['x'], 'notes.txt'), new File(['{}'], 'a.jsonl')],
      { applyAccept: false }
    );

    expect(await screen.findByText('Choose a .jsonl file.')).toBeInTheDocument();
    expect(
      screen.getByText('A file already exists at train/a.jsonl. Rename your file and try again.')
    ).toBeInTheDocument();
    expect(upload).not.toHaveBeenCalled();
  });

  it('keeps a failed upload visible', async () => {
    renderSummary({
      files: [],
      uploadFile: vi.fn<UploadFilesetFile>().mockRejectedValue(new Error('Disk full')),
    });

    await userEvent.upload(await openUpload('training'), new File(['{}'], 'a.jsonl'));

    expect(await screen.findByText('Disk full')).toBeInTheDocument();
    expect(screen.getByLabelText('Choose training files')).toBeInTheDocument();
  });

  it('hides the upload of a single-file section once it has a file', async () => {
    renderSummary({ files: [listed('validation.jsonl')] });

    expect(await screen.findByText('validation.jsonl')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Upload training files' })).toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: 'Upload validation files' })
    ).not.toBeInTheDocument();
  });

  it('reports uploading, blocks other uploads and aborts on close', async () => {
    const onUploadingChange = vi.fn();
    let uploadSignal: AbortSignal | undefined;
    renderSummary({
      files: [],
      onUploadingChange,
      uploadFile: (_workspace, _name, _path, _body, signal) => {
        uploadSignal = signal;
        return new Promise(() => {});
      },
    });

    await userEvent.upload(await openUpload('training'), new File(['{}'], 'a.jsonl'));

    await waitFor(() => expect(onUploadingChange).toHaveBeenLastCalledWith(true));
    expect(screen.getByRole('button', { name: 'Upload validation files' })).toBeDisabled();

    await userEvent.click(screen.getByRole('button', { name: 'Close file upload' }));

    expect(uploadSignal?.aborted).toBe(true);
    await waitFor(() => expect(onUploadingChange).toHaveBeenLastCalledWith(false));
    expect(screen.getByRole('button', { name: 'Upload validation files' })).toBeEnabled();
  });
});
