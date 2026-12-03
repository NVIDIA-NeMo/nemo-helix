// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  getFilesetFileContentQueryKey,
  type ListFilesetFiles,
  type ListFilesets,
  type RetrieveFileset,
  type UploadFilesetFile,
} from '@nemo/common/src/api/filesets/filesetPages';
import { FilesetFilePicker } from '@nemo/common/src/components/FilesetPicker/FilesetFilePicker';
import {
  FilesetFilePickerCore,
  type FilesetFilePickerCoreProps,
} from '@nemo/common/src/components/FilesetPicker/FilesetFilePickerCore';
import type { FilesetFileValue } from '@nemo/common/src/components/FilesetPicker/types';
import {
  filesListFilesetFiles,
  filesListFilesets,
  filesRetrieveFileset,
  filesUploadFile,
} from '@nemo/sdk/generated/platform/files';
import type {
  FilesetFileOutput,
  FilesetOutput,
  FilesetOutputsPage,
} from '@nemo/sdk/generated/platform/schema';
import { QueryClient, QueryClientProvider, QueryObserver } from '@tanstack/react-query';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { type ReactNode, useState } from 'react';
import { useController, useForm } from 'react-hook-form';

vi.mock('@nemo/sdk/generated/platform/files', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@nemo/sdk/generated/platform/files')>()),
  filesListFilesets: vi.fn(),
  filesRetrieveFileset: vi.fn(),
  filesListFilesetFiles: vi.fn(),
  filesUploadFile: vi.fn(),
}));

const fileset = (name: string): FilesetOutput => ({
  id: `default/${name}`,
  name,
  workspace: 'default',
  description: '',
  purpose: 'dataset',
  storage: { type: 'local', path: name },
  metadata: {},
  custom_fields: {},
  project: 'default',
  created_at: '2026-11-01T00:00:00Z',
  updated_at: '2026-11-01T00:00:00Z',
});

const filesetsPage = (filesets: FilesetOutput[]): FilesetOutputsPage => ({
  data: filesets,
  pagination: {
    page: 1,
    page_size: 20,
    current_page_size: filesets.length,
    total_pages: 1,
    total_results: filesets.length,
  },
});

const file = (path: string, size = 2048): FilesetFileOutput => ({
  path,
  size,
  file_ref: path,
  file_url: path,
});

const listFilesets = vi.fn<ListFilesets>();
const retrieveFileset = vi.fn<RetrieveFileset>();
const listFilesetFiles = vi.fn<ListFilesetFiles>();
const uploadFile = vi.fn<UploadFilesetFile>();

const testQueryClient = () => new QueryClient({ defaultOptions: { queries: { retry: false } } });

const withQueryClient = (ui: ReactNode, queryClient = testQueryClient()) => (
  <QueryClientProvider client={queryClient}>{ui}</QueryClientProvider>
);

interface HarnessProps extends Pick<FilesetFilePickerCoreProps, 'onBlur' | 'uploadFile'> {
  initial?: FilesetFileValue;
  onValue?: (value: FilesetFileValue) => void;
}

const Harness = ({
  initial = { filesetRef: null, filePath: null },
  onValue,
  onBlur,
  uploadFile,
}: HarnessProps) => {
  const [value, setValue] = useState<FilesetFileValue>(initial);
  return (
    <FilesetFilePickerCore
      workspace="default"
      label="Dataset"
      noun={{ one: 'dataset', many: 'datasets' }}
      acceptedFileExtensions={['.csv', '.parquet']}
      listFilesets={listFilesets}
      retrieveFileset={retrieveFileset}
      listFilesetFiles={listFilesetFiles}
      uploadFile={uploadFile}
      value={value}
      onBlur={onBlur}
      onChange={(next) => {
        setValue(next);
        onValue?.(next);
      }}
    />
  );
};

const pickFileset = async (name: string) => {
  await userEvent.click(screen.getByRole('combobox', { name: 'Dataset' }));
  await userEvent.click(await screen.findByRole('option', { name: new RegExp(name) }));
};

describe('FilesetFilePickerCore', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    retrieveFileset.mockImplementation(async (_workspace, name) => fileset(name));
    listFilesets.mockResolvedValue(filesetsPage([fileset('eval-a'), fileset('eval-b')]));
    listFilesetFiles.mockResolvedValue({
      data: [file('b.parquet'), file('a.csv'), file('notes.jsonl')],
    });
  });

  it('asks for a file only after a fileset is picked', async () => {
    render(withQueryClient(<Harness />));

    expect(screen.queryByRole('combobox', { name: 'File' })).not.toBeInTheDocument();
    await pickFileset('eval-a');

    expect(await screen.findByRole('combobox', { name: 'File' })).toBeInTheDocument();
    expect(screen.getByText('Select a .csv or .parquet file')).toBeInTheDocument();
  });

  it('lists the files of the picked fileset through the fetcher it is given', async () => {
    render(withQueryClient(<Harness initial={{ filesetRef: 'default/eval-a', filePath: null }} />));

    await userEvent.click(await screen.findByRole('combobox', { name: 'File' }));

    expect(await screen.findByRole('option', { name: /a\.csv/ })).toBeInTheDocument();
    expect(listFilesetFiles).toHaveBeenCalledWith(
      'default',
      'eval-a',
      undefined,
      expect.any(AbortSignal)
    );
  });

  it('lists ineligible files but never selects them', async () => {
    const onValue = vi.fn();
    render(withQueryClient(<Harness onValue={onValue} />));
    await pickFileset('eval-a');
    onValue.mockClear();

    await userEvent.click(await screen.findByRole('combobox', { name: 'File' }));
    const jsonl = await screen.findByRole('option', { name: /notes\.jsonl/ });
    expect(jsonl).toHaveTextContent('Needs .csv or .parquet');
    await userEvent.click(jsonl);
    expect(onValue).not.toHaveBeenCalled();

    await userEvent.click(screen.getByRole('option', { name: /a\.csv/ }));
    expect(onValue).toHaveBeenLastCalledWith({ filesetRef: 'default/eval-a', filePath: 'a.csv' });
  });

  it('says when no file in the fileset can be used', async () => {
    listFilesetFiles.mockResolvedValue({ data: [file('notes.jsonl')] });
    render(withQueryClient(<Harness initial={{ filesetRef: 'default/eval-a', filePath: null }} />));

    expect(
      await screen.findByText('This dataset has no .csv or .parquet files')
    ).toBeInTheDocument();
    expect(screen.getByRole('combobox', { name: 'File' })).toBeEnabled();
  });

  it('says when the fileset is empty', async () => {
    listFilesetFiles.mockResolvedValue({ data: [] });
    render(withQueryClient(<Harness initial={{ filesetRef: 'default/eval-a', filePath: null }} />));

    expect(await screen.findByText('This dataset has no files')).toBeInTheDocument();
  });

  it('clears the file when the fileset changes', async () => {
    const onValue = vi.fn();
    render(
      withQueryClient(
        <Harness initial={{ filesetRef: 'default/eval-a', filePath: 'a.csv' }} onValue={onValue} />
      )
    );

    await pickFileset('eval-b');

    expect(onValue).toHaveBeenLastCalledWith({ filesetRef: 'default/eval-b', filePath: null });
  });

  it('reports blur only from the File field once a fileset is picked', async () => {
    const onBlur = vi.fn();
    render(withQueryClient(<Harness onBlur={onBlur} />));
    await pickFileset('eval-a');
    onBlur.mockClear();

    await userEvent.tab();
    expect(onBlur).not.toHaveBeenCalled();

    await userEvent.click(await screen.findByRole('combobox', { name: 'File' }));
    await userEvent.tab();
    expect(onBlur).toHaveBeenCalled();
  });
});

describe('FilesetFilePickerCore uploads', () => {
  const picked = { filesetRef: 'default/eval-a', filePath: null };
  const uploadInput = () => screen.findByLabelText('Upload a file');

  beforeEach(() => {
    vi.clearAllMocks();
    retrieveFileset.mockImplementation(async (_workspace, name) => fileset(name));
    listFilesets.mockResolvedValue(filesetsPage([fileset('eval-a')]));
    listFilesetFiles.mockResolvedValue({ data: [file('a.csv')] });
  });

  it('uploads a file into a local fileset and selects it', async () => {
    const onValue = vi.fn();
    uploadFile.mockImplementation(async (_workspace, _name, path) => {
      listFilesetFiles.mockResolvedValue({ data: [file('a.csv'), file(path)] });
      return file(path);
    });
    render(withQueryClient(<Harness initial={picked} onValue={onValue} uploadFile={uploadFile} />));
    expect(await screen.findByText('OR')).toBeInTheDocument();

    await userEvent.upload(await uploadInput(), new File(['q,a'], 'new.csv'));

    await waitFor(() =>
      expect(onValue).toHaveBeenLastCalledWith({
        filesetRef: 'default/eval-a',
        filePath: 'new.csv',
      })
    );
    expect(uploadFile).toHaveBeenCalledWith(
      'default',
      'eval-a',
      'new.csv',
      expect.any(Blob),
      expect.any(AbortSignal)
    );
    await waitFor(() =>
      expect(screen.getByRole('combobox', { name: 'File' })).toHaveValue('new.csv')
    );
    expect(screen.queryByText('OR')).not.toBeInTheDocument();
  });

  it('finishes an upload without waiting for its preview to reload', async () => {
    const queryClient = testQueryClient();
    const previewKey = [
      ...getFilesetFileContentQueryKey('default', 'eval-a', 'new.csv'),
      'preview',
    ];
    queryClient.setQueryData(previewKey, 'old rows');
    const unsubscribe = new QueryObserver(queryClient, {
      queryKey: previewKey,
      queryFn: () => new Promise<string>(() => {}),
      staleTime: Infinity,
    }).subscribe(() => {});
    uploadFile.mockResolvedValue(file('new.csv'));
    const onValue = vi.fn();
    render(
      withQueryClient(
        <Harness initial={picked} onValue={onValue} uploadFile={uploadFile} />,
        queryClient
      )
    );

    await userEvent.upload(await uploadInput(), new File(['q,a'], 'new.csv'));

    await waitFor(() => expect(onValue).toHaveBeenCalled());
    unsubscribe();
  });

  it('refreshes a cached preview of the path it uploads to', async () => {
    const queryClient = testQueryClient();
    const previewKey = [
      ...getFilesetFileContentQueryKey('default', 'eval-a', 'new.csv'),
      'preview',
    ];
    queryClient.setQueryData(previewKey, 'old rows');
    uploadFile.mockResolvedValue(file('new.csv'));
    const onValue = vi.fn();
    render(
      withQueryClient(
        <Harness initial={picked} onValue={onValue} uploadFile={uploadFile} />,
        queryClient
      )
    );

    await userEvent.upload(await uploadInput(), new File(['q,a'], 'new.csv'));

    await waitFor(() => expect(onValue).toHaveBeenCalled());
    expect(queryClient.getQueryState(previewKey)?.isInvalidated).toBe(true);
  });

  it.each([
    ['a file with another extension', 'notes.txt', 'Choose a .csv or .parquet file.'],
    [
      'a name already in the fileset',
      'a.csv',
      'A file with this name already exists. Rename your file or select the existing file.',
    ],
  ])('refuses %s without uploading', async (_case, name, message) => {
    render(withQueryClient(<Harness initial={picked} uploadFile={uploadFile} />));
    await screen.findByRole('combobox', { name: 'File' });
    await waitFor(() => expect(listFilesetFiles).toHaveBeenCalled());

    await userEvent.upload(await uploadInput(), new File(['x'], name), { applyAccept: false });

    expect(await screen.findByText(message)).toBeInTheDocument();
    expect(uploadFile).not.toHaveBeenCalled();
  });

  it('clears an uploaded file when its card is removed', async () => {
    const onValue = vi.fn();
    uploadFile.mockImplementation(async (_workspace, _name, path) => {
      listFilesetFiles.mockResolvedValue({ data: [file('a.csv'), file(path)] });
      return file(path);
    });
    render(withQueryClient(<Harness initial={picked} onValue={onValue} uploadFile={uploadFile} />));
    await userEvent.upload(await uploadInput(), new File(['q,a'], 'new.csv'));
    await waitFor(() =>
      expect(onValue).toHaveBeenLastCalledWith({
        filesetRef: 'default/eval-a',
        filePath: 'new.csv',
      })
    );

    await userEvent.click(screen.getByRole('button', { name: 'Remove file' }));

    expect(onValue).toHaveBeenLastCalledWith({ filesetRef: 'default/eval-a', filePath: null });
    expect(await uploadInput()).toBeInTheDocument();
  });

  it('reports a failed upload and leaves the value alone', async () => {
    const onValue = vi.fn();
    uploadFile.mockRejectedValue(new Error('boom'));
    render(withQueryClient(<Harness initial={picked} onValue={onValue} uploadFile={uploadFile} />));

    await userEvent.upload(await uploadInput(), new File(['q,a'], 'new.csv'));

    expect(await screen.findByText('boom')).toBeInTheDocument();
    expect(onValue).not.toHaveBeenCalled();
    expect(listFilesetFiles).toHaveBeenCalledTimes(2);
  });

  it('offers no upload into an external fileset', async () => {
    retrieveFileset.mockImplementation(async (_workspace, name) => ({
      ...fileset(name),
      storage: { type: 'huggingface', repo_id: `nvidia/${name}` },
    }));
    render(withQueryClient(<Harness initial={picked} uploadFile={uploadFile} />));
    await screen.findByRole('combobox', { name: 'File' });
    await waitFor(() => expect(retrieveFileset).toHaveBeenCalled());

    expect(screen.queryByLabelText('Upload a file')).not.toBeInTheDocument();
  });

  it.each([
    ['still loading', 'Loading files…', () => new Promise<never>(() => {})],
    ['failed to load', "Couldn't load files", () => Promise.reject(new Error('boom'))],
  ])(
    'offers no upload while the file listing is %s',
    async (_case, emptyMessage, listing: () => ReturnType<ListFilesetFiles>) => {
      listFilesetFiles.mockImplementation(listing);
      render(withQueryClient(<Harness initial={picked} uploadFile={uploadFile} />));
      await waitFor(() => expect(retrieveFileset).toHaveBeenCalled());

      await userEvent.click(await screen.findByRole('combobox', { name: 'File' }));
      await waitFor(() =>
        expect(
          screen
            .getAllByRole('listbox')
            .some((listbox) => listbox.getAttribute('data-empty-message') === emptyMessage)
        ).toBe(true)
      );

      expect(screen.queryByLabelText('Upload a file')).not.toBeInTheDocument();
    }
  );

  it('does not select or allow another upload while a cancelled one finishes', async () => {
    const onValue = vi.fn();
    let release: (files: FilesetFileOutput[]) => void = () => {};
    uploadFile.mockImplementation(async (_workspace, _name, path) => {
      listFilesetFiles.mockImplementation(
        () => new Promise((resolve) => (release = (files) => resolve({ data: files })))
      );
      return file(path);
    });
    render(withQueryClient(<Harness initial={picked} onValue={onValue} uploadFile={uploadFile} />));

    await userEvent.upload(await uploadInput(), new File(['q,a'], 'new.csv'));
    await waitFor(() => expect(listFilesetFiles).toHaveBeenCalledTimes(2));
    await userEvent.click(screen.getByRole('button', { name: 'Cancel upload' }));

    expect(screen.queryByLabelText('Upload a file')).not.toBeInTheDocument();
    release([file('a.csv'), file('new.csv')]);

    expect(await uploadInput()).toBeInTheDocument();
    expect(onValue).not.toHaveBeenCalledWith({ filesetRef: 'default/eval-a', filePath: 'new.csv' });
  });

  it('clears a cancelled upload even when the listing refresh fails', async () => {
    uploadFile.mockImplementation((_workspace, _name, _path, _body, signal) => {
      listFilesetFiles.mockRejectedValue(new Error('listing down'));
      return new Promise((_resolve, reject) =>
        signal?.addEventListener('abort', () => reject(new Error('aborted')))
      );
    });
    render(withQueryClient(<Harness initial={picked} uploadFile={uploadFile} />));
    await userEvent.upload(await uploadInput(), new File(['q,a'], 'new.csv'));

    await userEvent.click(await screen.findByRole('button', { name: 'Cancel upload' }));

    await waitFor(() =>
      expect(screen.queryByRole('button', { name: 'Cancel upload' })).not.toBeInTheDocument()
    );
    expect(screen.getByRole('combobox', { name: 'Dataset' })).toBeEnabled();
  });

  it('abandons a running upload when the picker unmounts', async () => {
    const onValue = vi.fn();
    let uploadSignal: AbortSignal | undefined;
    let finish: () => void = () => {};
    uploadFile.mockImplementation((_workspace, _name, path, _body, signal) => {
      uploadSignal = signal;
      return new Promise((resolve) => {
        finish = () => resolve(file(path));
      });
    });
    const { unmount } = render(
      withQueryClient(<Harness initial={picked} onValue={onValue} uploadFile={uploadFile} />)
    );
    await userEvent.upload(await uploadInput(), new File(['q,a'], 'new.csv'));
    await waitFor(() => expect(uploadFile).toHaveBeenCalled());

    unmount();
    expect(uploadSignal?.aborted).toBe(true);
    finish();
    await new Promise((resolve) => setTimeout(resolve, 0));

    expect(onValue).not.toHaveBeenCalledWith({ filesetRef: 'default/eval-a', filePath: 'new.csv' });
  });

  it('waits for the listing refresh before offering another upload after a cancel', async () => {
    let release: (files: FilesetFileOutput[]) => void = () => {};
    uploadFile.mockImplementation((_workspace, _name, _path, _body, signal) => {
      listFilesetFiles.mockImplementation(
        () => new Promise((resolve) => (release = (files) => resolve({ data: files })))
      );
      return new Promise((_resolve, reject) =>
        signal?.addEventListener('abort', () => reject(new Error('aborted')))
      );
    });
    render(withQueryClient(<Harness initial={picked} uploadFile={uploadFile} />));
    await userEvent.upload(await uploadInput(), new File(['q,a'], 'new.csv'));

    await userEvent.click(await screen.findByRole('button', { name: 'Cancel upload' }));
    await waitFor(() => expect(listFilesetFiles).toHaveBeenCalledTimes(2));

    expect(screen.queryByLabelText('Upload a file')).not.toBeInTheDocument();
    release([file('a.csv'), file('new.csv')]);
    expect(await uploadInput()).toBeInTheDocument();
  });

  it('offers no upload without an upload fetcher', async () => {
    render(withQueryClient(<Harness initial={picked} />));
    await screen.findByRole('combobox', { name: 'File' });

    expect(screen.queryByText('OR')).not.toBeInTheDocument();
    expect(retrieveFileset).not.toHaveBeenCalled();
  });

  it('hides the upload once a file is picked from the list', async () => {
    render(withQueryClient(<Harness initial={picked} uploadFile={uploadFile} />));
    expect(await uploadInput()).toBeInTheDocument();

    await userEvent.click(screen.getByRole('combobox', { name: 'File' }));
    await userEvent.click(await screen.findByRole('option', { name: /a\.csv/ }));

    expect(screen.queryByLabelText('Upload a file')).not.toBeInTheDocument();
  });
});

interface Form {
  source: FilesetFileValue;
}

const FormHarness = () => {
  const { control, reset } = useForm<Form>({
    defaultValues: { source: { filesetRef: null, filePath: null } },
  });
  const { field } = useController({ name: 'source', control });
  return (
    <>
      <FilesetFilePickerCore
        workspace="default"
        label="Dataset"
        listFilesets={listFilesets}
        retrieveFileset={retrieveFileset}
        listFilesetFiles={listFilesetFiles}
        value={field.value}
        onChange={field.onChange}
        onBlur={field.onBlur}
      />
      <button type="button" onClick={() => reset()}>
        Reset
      </button>
    </>
  );
};

describe('FilesetFilePickerCore in a form', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    retrieveFileset.mockImplementation(async (_workspace, name) => fileset(name));
    listFilesets.mockResolvedValue(filesetsPage([fileset('eval-a')]));
    listFilesetFiles.mockResolvedValue({ data: [file('a.csv')] });
  });

  it('drops a fileset picked without a file when the form resets', async () => {
    render(withQueryClient(<FormHarness />));
    await pickFileset('eval-a');
    expect(await screen.findByRole('combobox', { name: 'File' })).toBeInTheDocument();

    await userEvent.click(screen.getByRole('button', { name: 'Reset' }));

    await waitFor(() =>
      expect(screen.queryByRole('combobox', { name: 'File' })).not.toBeInTheDocument()
    );
    expect(screen.getByRole('combobox', { name: 'Dataset' })).toHaveValue('');
  });
});

describe('FilesetFilePicker', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(filesListFilesets).mockResolvedValue(filesetsPage([fileset('eval-a')]));
    vi.mocked(filesRetrieveFileset).mockImplementation(async (_workspace, name) => fileset(name));
    vi.mocked(filesListFilesetFiles).mockResolvedValue({ data: [file('a.csv')] });
  });

  it('uploads through the SDK when allowUpload is set', async () => {
    vi.mocked(filesUploadFile).mockResolvedValue(file('new.csv'));
    render(
      withQueryClient(
        <FilesetFilePicker
          workspace="default"
          label="Dataset"
          allowUpload
          value={{ filesetRef: 'default/eval-a', filePath: null }}
          onChange={vi.fn()}
        />
      )
    );

    await userEvent.upload(
      await screen.findByLabelText('Upload a file'),
      new File(['x'], 'new.csv')
    );

    await waitFor(() => expect(filesUploadFile).toHaveBeenCalled());
  });

  it("runs on Studio's SDK fetchers", async () => {
    render(
      withQueryClient(
        <FilesetFilePicker
          workspace="default"
          label="Dataset"
          value={{ filesetRef: 'default/eval-a', filePath: 'a.csv' }}
          onChange={vi.fn()}
        />
      )
    );

    await waitFor(() =>
      expect(screen.getByRole('combobox', { name: 'File' })).toHaveValue('a.csv')
    );
    expect(filesListFilesets).toHaveBeenCalled();
    expect(filesListFilesetFiles).toHaveBeenCalledWith(
      'default',
      'eval-a',
      undefined,
      expect.any(AbortSignal)
    );
  });
});
