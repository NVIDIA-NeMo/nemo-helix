// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { FilesetFilePicker } from '@nemo/common/src/components/FilesetPicker/FilesetFilePicker';
import {
  STORY_FILES,
  type StorageType,
  storyFileset,
} from '@nemo/common/src/components/FilesetPicker/storyData';
import type { FilesetFileValue } from '@nemo/common/src/components/FilesetPicker/types';
import { getEntityReference } from '@nemo/common/src/namedEntity';
import { ToastProvider } from '@nemo/common/src/providers/toast/ToastProvider';
import type { FilesetFileOutput, FilesetOutput } from '@nemo/sdk/generated/platform/schema';
import { Panel, Text } from '@nvidia/foundations-react-core';
import type { Meta, StoryObj } from '@storybook/react';
import { CreateFilesetPanel } from '@studio/components/CreateFilesetPanel';
import { DatasetPicker } from '@studio/components/DatasetPicker';
import { http, HttpResponse } from 'msw';
import { type ReactElement, useState } from 'react';

const FILESETS_URL = '*/apis/files/v2/workspaces/:workspace/filesets';
const STORAGE_TYPES: readonly string[] = ['local', 's3', 'huggingface', 'ngc', 'github'];

const isStorageType = (value: unknown): value is StorageType =>
  typeof value === 'string' && STORAGE_TYPES.includes(value);

const createdDataset = (body: unknown): FilesetOutput => {
  const fields = typeof body === 'object' && body !== null ? body : {};
  const name = 'name' in fields && typeof fields.name === 'string' ? fields.name : 'new-dataset';
  const storage = 'storage' in fields && typeof fields.storage === 'object' ? fields.storage : null;
  const type = storage && 'type' in storage && isStorageType(storage.type) ? storage.type : 'local';
  return storyFileset(name, 'dataset', type);
};

const page = (data: unknown[]) =>
  HttpResponse.json({
    data,
    pagination: {
      page: 1,
      page_size: 20,
      current_page_size: data.length,
      total_pages: 1,
      total_results: data.length,
    },
  });

/** An in-memory files API: datasets created in the panel, and files uploaded into them, show up. */
const filesApi = (initial: FilesetOutput[]) => {
  const datasets = [...initial];
  const filesByDataset: Record<string, FilesetFileOutput[]> = { ...STORY_FILES };
  return [
    http.get(FILESETS_URL, ({ request }) => {
      const params = new URL(request.url).searchParams;
      const exact = params.get('filter[name]');
      const term = (params.get('filter[name][$like]') ?? '').replaceAll('%', '').toLowerCase();
      return page(
        datasets.filter((d) =>
          exact !== null ? d.name === exact : d.name.toLowerCase().includes(term)
        )
      );
    }),
    http.get(`${FILESETS_URL}/:name/files`, ({ params }) =>
      HttpResponse.json({ data: filesByDataset[String(params.name)] ?? [] })
    ),
    http.get(`${FILESETS_URL}/:name`, ({ params }) => {
      const found = datasets.find((d) => d.name === params.name);
      return found
        ? HttpResponse.json(found)
        : HttpResponse.json({ detail: 'Not found' }, { status: 404 });
    }),
    http.post(FILESETS_URL, async ({ request }) => {
      const created = createdDataset(await request.json());
      datasets.unshift(created);
      return HttpResponse.json(created);
    }),
    http.put(`${FILESETS_URL}/:name/-/*`, async ({ request, params }) => {
      const name = String(params.name);
      const path = decodeURIComponent(new URL(request.url).pathname.split('/-/')[1] ?? '');
      const size = (await request.blob()).size;
      filesByDataset[name] = [
        ...(filesByDataset[name] ?? []).filter((file) => file.path !== path),
        { path, size, file_ref: path, file_url: path },
      ];
      return new HttpResponse(null, { status: 200 });
    }),
    http.get('*/apis/secrets/v2/workspaces/:workspace/secrets', () => page([])),
  ];
};

function Harness(): ReactElement {
  const [value, setValue] = useState<string | null>(null);
  return (
    <ToastProvider>
      <Panel className="max-w-[640px]">
        <DatasetPicker
          workspace="default"
          label="Training dataset"
          value={value}
          onChange={setValue}
        />
        <Text kind="body/regular/xs" className="mt-4 block text-secondary">
          value: {value ?? 'null'}
        </Text>
      </Panel>
    </ToastProvider>
  );
}

// The file picker with the same New dataset wiring DatasetPicker has, as a form would add it.
function FileHarness(): ReactElement {
  const [value, setValue] = useState<FilesetFileValue>({ filesetRef: null, filePath: null });
  const [panelOpen, setPanelOpen] = useState(false);
  return (
    <ToastProvider>
      <Panel className="max-w-[640px]">
        <FilesetFilePicker
          workspace="default"
          label="Evaluation dataset"
          purpose="dataset"
          noun={{ one: 'dataset', many: 'datasets' }}
          acceptedFileExtensions={['.csv', '.parquet']}
          value={value}
          onChange={setValue}
          onRequestNew={() => setPanelOpen(true)}
        />
        <CreateFilesetPanel
          open={panelOpen}
          workspace="default"
          onClose={() => setPanelOpen(false)}
          onCreated={(fileset) =>
            setValue({ filesetRef: getEntityReference(fileset), filePath: null })
          }
        />
        <Text kind="body/regular/xs" className="mt-4 block text-secondary">
          value: {JSON.stringify(value)}
        </Text>
      </Panel>
    </ToastProvider>
  );
}

const meta = {
  title: 'Components/DatasetPicker',
  component: Harness,
  parameters: {
    msw: {
      handlers: filesApi([
        storyFileset('sft-chat-v3', 'dataset', 'local'),
        storyFileset('support-transcripts-raw', 'dataset', 's3'),
        storyFileset('nemotron-personas', 'dataset', 'huggingface'),
      ]),
    },
  },
} satisfies Meta<typeof Harness>;

export default meta;
type Story = StoryObj<typeof meta>;

/** Pick "New dataset" to open the Create Dataset panel; the dataset it creates becomes the value. */
export const Default: Story = {};

export const EmptyWorkspace: Story = {
  parameters: { msw: { handlers: filesApi([]) } },
};

/** Pick `sft-chat-v3` and a file, or "New dataset", upload files to create one, then pick its file. */
export const WithFilePicker: Story = {
  render: () => <FileHarness />,
};
