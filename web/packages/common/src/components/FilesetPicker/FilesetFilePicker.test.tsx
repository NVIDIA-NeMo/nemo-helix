// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type {
  ListFilesetFiles,
  ListFilesets,
  RetrieveFileset,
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
} from '@nemo/sdk/generated/platform/files';
import type {
  FilesetFileOutput,
  FilesetOutput,
  FilesetOutputsPage,
} from '@nemo/sdk/generated/platform/schema';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { type ReactNode, useState } from 'react';
import { useController, useForm } from 'react-hook-form';

vi.mock('@nemo/sdk/generated/platform/files', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@nemo/sdk/generated/platform/files')>()),
  filesListFilesets: vi.fn(),
  filesRetrieveFileset: vi.fn(),
  filesListFilesetFiles: vi.fn(),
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

const withQueryClient = (ui: ReactNode) => (
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    {ui}
  </QueryClientProvider>
);

interface HarnessProps extends Pick<FilesetFilePickerCoreProps, 'onBlur'> {
  initial?: FilesetFileValue;
  onValue?: (value: FilesetFileValue) => void;
}

const Harness = ({
  initial = { filesetRef: null, filePath: null },
  onValue,
  onBlur,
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

  it('flags a saved file that is no longer in the fileset', async () => {
    render(
      withQueryClient(<Harness initial={{ filesetRef: 'default/eval-a', filePath: 'gone.csv' }} />)
    );

    expect(
      await screen.findByText('This file is no longer in this dataset. Select another one.')
    ).toBeInTheDocument();
    expect(screen.getByRole('combobox', { name: 'File' })).toHaveValue('gone.csv');
  });

  it('reports a failed file listing on the field even with a saved file', async () => {
    listFilesetFiles.mockRejectedValue(new Error('boom'));
    render(
      withQueryClient(<Harness initial={{ filesetRef: 'default/eval-a', filePath: 'a.csv' }} />)
    );

    expect(
      await screen.findByText("Couldn't load the files in this dataset. Try again later.")
    ).toBeInTheDocument();
    expect(screen.getByRole('combobox', { name: 'File' })).toHaveValue('a.csv');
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
