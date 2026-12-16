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
import { AxiosError, AxiosHeaders } from 'axios';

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
    upload: { destinationPath: (fileName) => `validation/${fileName}` },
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
  return screen.getByLabelText(`Choose files for ${label}`);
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
      expect(screen.queryByLabelText('Choose files for training')).not.toBeInTheDocument()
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
      screen.getByText(
        'train/a.jsonl already exists or is selected. Choose a different filename or dataset.'
      )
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
    expect(screen.getByLabelText('Choose files for training')).toBeInTheDocument();
  });

  it("shows the service's reason for a failed upload", async () => {
    const response = {
      data: { detail: "Access denied: This fileset's files are immutable" },
      status: 403,
      statusText: 'Forbidden',
      headers: {},
      config: { headers: new AxiosHeaders() },
    };
    renderSummary({
      files: [],
      uploadFile: vi
        .fn<UploadFilesetFile>()
        .mockRejectedValue(new AxiosError('Forbidden', '403', undefined, undefined, response)),
    });

    await userEvent.upload(await openUpload('training'), new File(['{}'], 'a.jsonl'));

    expect(
      await screen.findByText("Access denied: This fileset's files are immutable")
    ).toBeInTheDocument();
  });

  it('retries a failed upload while another is still uploading', async () => {
    let attempts = 0;
    const { upload } = renderSummary({
      files: [],
      uploadFile: async (_workspace, _name, path) => {
        if (path === 'train/slow.jsonl') {
          return new Promise(() => {});
        }
        attempts += 1;
        if (attempts === 1) {
          throw new Error('Bad gateway');
        }
        return listed(path);
      },
    });

    await userEvent.upload(await openUpload('training'), [
      new File(['{}'], 'slow.jsonl'),
      new File(['{}'], 'flaky.jsonl'),
    ]);
    await screen.findByText('Bad gateway');
    for (const retry of screen.getAllByRole('button', { name: 'Retry upload' })) {
      await userEvent.click(retry);
    }

    expect(await screen.findByText('train/flaky.jsonl')).toBeInTheDocument();
    expect(upload).toHaveBeenCalledTimes(3);
  });

  it('blocks uploads until a failed listing refresh succeeds', async () => {
    const { listFilesetFiles } = renderSummary({ files: [] });
    expect(await screen.findByText('No training found')).toBeInTheDocument();
    listFilesetFiles.mockRejectedValueOnce(new Error('Service unavailable'));

    await userEvent.upload(await openUpload('training'), new File(['{}'], 'a.jsonl'));

    expect(await screen.findByText("Couldn't refresh the files in chat.")).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Upload training files' })).toBeDisabled();

    await userEvent.click(screen.getByRole('button', { name: 'Retry' }));

    expect(await screen.findByText('train/a.jsonl')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Upload training files' })).toBeEnabled();
  });

  it('keeps Cancel on a running upload while a failed refresh blocks new picks', async () => {
    const { listFilesetFiles } = renderSummary({
      files: [],
      uploadFile: async (_workspace, _name, path) => {
        if (path === 'train/slow.jsonl') {
          return new Promise(() => {});
        }
        return listed(path);
      },
    });
    expect(await screen.findByText('No training found')).toBeInTheDocument();
    listFilesetFiles.mockRejectedValue(new Error('Service unavailable'));

    await userEvent.upload(await openUpload('training'), [
      new File(['{}'], 'slow.jsonl'),
      new File(['{}'], 'fast.jsonl'),
    ]);

    expect(await screen.findByText("Couldn't refresh the files in chat.")).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Cancel upload' })).toBeInTheDocument();
  });

  it('keeps each card until the listing has its file when uploads finish together', async () => {
    const finishUpload = new Map<string, () => void>();
    const { listFilesetFiles } = renderSummary({
      files: [],
      uploadFile: (_workspace, _name, path) =>
        new Promise((resolve) => {
          finishUpload.set(path, () => resolve(listed(path)));
        }),
    });
    expect(await screen.findByText('No training found')).toBeInTheDocument();
    let releaseListing = () => {};
    listFilesetFiles.mockImplementation(
      () =>
        new Promise((resolve) => {
          releaseListing = () =>
            resolve({ data: [listed('train/a.jsonl'), listed('train/b.jsonl')] });
        })
    );

    await userEvent.upload(await openUpload('training'), [
      new File(['{}'], 'a.jsonl'),
      new File(['{}'], 'b.jsonl'),
    ]);
    await waitFor(() => expect(finishUpload.size).toBe(2));
    finishUpload.get('train/a.jsonl')?.();
    await waitFor(() => expect(listFilesetFiles).toHaveBeenCalledTimes(2));
    finishUpload.get('train/b.jsonl')?.();
    // The second upload's refresh restarts the first one's; the first card must still wait for it.
    await waitFor(() => expect(listFilesetFiles).toHaveBeenCalledTimes(3));
    expect(screen.getByText('a.jsonl')).toBeInTheDocument();
    expect(screen.queryByText('train/a.jsonl')).not.toBeInTheDocument();

    releaseListing();

    expect(await screen.findByText('train/a.jsonl')).toBeInTheDocument();
    expect(screen.getByText('train/b.jsonl')).toBeInTheDocument();
  });

  it('keeps the listed files when a refresh after an upload fails', async () => {
    const { listFilesetFiles } = renderSummary({ files: [listed('train/a.jsonl')] });
    expect(await screen.findByText('train/a.jsonl')).toBeInTheDocument();
    listFilesetFiles.mockRejectedValue(new Error('Service unavailable'));

    await userEvent.upload(await openUpload('training'), new File(['{}'], 'b.jsonl'));

    expect(await screen.findByText("Couldn't refresh the files in chat.")).toBeInTheDocument();
    expect(screen.getByText('train/a.jsonl')).toBeInTheDocument();
  });

  it('reports uploading, blocks other uploads and new picks, and cancels on remove', async () => {
    const onUploadingChange = vi.fn();
    let uploadSignal: AbortSignal | undefined;
    const { upload } = renderSummary({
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
    expect(screen.queryByLabelText('Choose files for training')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Close file upload' })).not.toBeInTheDocument();

    await userEvent.click(screen.getByRole('button', { name: 'Cancel upload' }));

    expect(uploadSignal?.aborted).toBe(true);
    expect(upload).toHaveBeenCalledTimes(1);
    expect(onUploadingChange).toHaveBeenLastCalledWith(false);
    expect(screen.getByRole('button', { name: 'Upload validation files' })).toBeEnabled();
    expect(screen.getByLabelText('Choose files for training')).toBeInTheDocument();
  });

  it('closes the upload area', async () => {
    renderSummary({ files: [] });

    await openUpload('training');
    await userEvent.click(screen.getByRole('button', { name: 'Close file upload' }));

    expect(screen.queryByLabelText('Choose files for training')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Upload training files' })).toBeEnabled();
  });
});
