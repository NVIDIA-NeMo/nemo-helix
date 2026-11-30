// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { FilesetFileOutput, FilesetOutput } from '@nemo/sdk/generated/platform/schema';
import { http, HttpResponse } from 'msw';

export type StorageType = 'local' | 's3' | 'huggingface' | 'ngc' | 'github';

const storage = (type: StorageType, name: string): FilesetOutput['storage'] => {
  switch (type) {
    case 'local':
      return { type, path: name };
    case 's3':
      return { type, bucket: name };
    case 'huggingface':
      return { type, repo_id: `nvidia/${name}` };
    case 'ngc':
      return { type, org: 'nvidia', team: 'nemo', target: name, api_key_secret: 'ngc-key' };
    case 'github':
      return { type, owner: 'nvidia', repo: name };
  }
};

export const storyFileset = (
  name: string,
  purpose: FilesetOutput['purpose'],
  storageType: StorageType
): FilesetOutput => ({
  id: `default/${name}`,
  name,
  workspace: 'default',
  description: '',
  purpose,
  storage: storage(storageType, name),
  metadata: {},
  custom_fields: {},
  project: 'default',
  created_at: '2026-11-01T00:00:00Z',
  updated_at: '2026-11-01T00:00:00Z',
});

export const STORY_FILESETS: FilesetOutput[] = [
  storyFileset('sft-chat-v3', 'dataset', 'local'),
  storyFileset('sft-chat-v2', 'dataset', 'local'),
  storyFileset('support-transcripts-raw', 'dataset', 's3'),
  storyFileset('nemotron-personas', 'dataset', 'huggingface'),
  storyFileset('ngc-eval-suite', 'dataset', 'ngc'),
  storyFileset('grpo-reward-env', 'environment', 'local'),
  storyFileset('gym-env-package', 'generic', 'github'),
];

const file = (path: string, size: number): FilesetFileOutput => ({
  path,
  size,
  file_ref: path,
  file_url: path,
});

export const STORY_FILES: Record<string, FilesetFileOutput[]> = {
  'sft-chat-v3': [
    file('eval/questions.csv', 48_213),
    file('eval/questions.parquet', 21_904),
    file('train/chat-00001.jsonl', 4_812_334),
    file('README.md', 1_204),
  ],
  'sft-chat-v2': [file('train.jsonl', 2_381_002), file('validation.jsonl', 240_118)],
  'support-transcripts-raw': [],
};

export const listFilesetsHandler = (filesets: FilesetOutput[]) =>
  http.get('*/apis/files/v2/workspaces/:workspace/filesets', ({ request }) => {
    const params = new URL(request.url).searchParams;
    const term = (params.get('filter[name][$like]') ?? '').replaceAll('%', '').toLowerCase();
    const purposes = [
      ...params.getAll('filter[purpose]'),
      ...params.getAll('filter[purpose][$in]'),
    ];
    const data = filesets.filter(
      (f) =>
        f.name.toLowerCase().includes(term) &&
        (purposes.length === 0 || purposes.includes(f.purpose))
    );
    return HttpResponse.json({
      data,
      pagination: {
        page: 1,
        page_size: 20,
        current_page_size: data.length,
        total_pages: 1,
        total_results: data.length,
      },
    });
  });

export const listFilesetFilesHandler = (filesByFileset: Record<string, FilesetFileOutput[]>) =>
  http.get('*/apis/files/v2/workspaces/:workspace/filesets/:name/files', ({ params }) =>
    HttpResponse.json({ data: filesByFileset[String(params.name)] ?? [] })
  );

export const retrieveFilesetHandler = (filesets: FilesetOutput[]) =>
  http.get('*/apis/files/v2/workspaces/:workspace/filesets/:name', ({ params }) => {
    const found = filesets.find((fileset) => fileset.name === params.name);
    return found
      ? HttpResponse.json(found)
      : HttpResponse.json({ detail: 'Not found' }, { status: 404 });
  });

/** Adds each uploaded file to `filesByFileset`, so the listing handler returns it afterwards. */
export const uploadFileHandler = (filesByFileset: Record<string, FilesetFileOutput[]>) =>
  http.put(
    '*/apis/files/v2/workspaces/:workspace/filesets/:name/-/*',
    async ({ request, params }) => {
      const name = String(params.name);
      const path = decodeURIComponent(new URL(request.url).pathname.split('/-/')[1] ?? '');
      const uploaded: FilesetFileOutput = {
        path,
        size: (await request.blob()).size,
        file_ref: path,
        file_url: path,
      };
      filesByFileset[name] = [...(filesByFileset[name] ?? []), uploaded];
      return HttpResponse.json(uploaded);
    }
  );
