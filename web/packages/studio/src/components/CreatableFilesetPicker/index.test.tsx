// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { FilesetOutput } from '@nemo/sdk/generated/platform/schema';
import { CreatableFilesetPicker } from '@studio/components/CreatableFilesetPicker';
import { PLATFORM_BASE_URL } from '@studio/constants/environment';
import { server } from '@studio/mocks/node';
import { render, screen } from '@studio/tests/util/render';
import { waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { useState } from 'react';

const WS = 'default';
const FILESETS_URL = `${PLATFORM_BASE_URL}/apis/files/v2/workspaces/:workspace/filesets`;
const SECRETS_URL = `${PLATFORM_BASE_URL}/apis/secrets/v2/workspaces/:workspace/secrets`;
const HF_MODEL_URL = 'https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct';

const filesetRecord = (name: string): FilesetOutput =>
  ({
    id: `fs-${name}`,
    name,
    workspace: WS,
    description: '',
    purpose: 'model',
    storage: { type: 'huggingface', repo_id: 'Qwen/Qwen2.5-0.5B-Instruct', repo_type: 'model' },
    metadata: {},
    custom_fields: {},
    project: WS,
    created_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:00:00Z',
  }) as FilesetOutput;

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

function Host({ onChange }: { onChange: (value: string | null) => void }) {
  const [value, setValue] = useState<string | null>(null);
  return (
    <CreatableFilesetPicker
      purpose="model"
      workspace={WS}
      label="Model fileset"
      value={value}
      onChange={(next) => {
        onChange(next);
        setValue(next);
      }}
    />
  );
}

describe('CreatableFilesetPicker', () => {
  let createBodies: Record<string, unknown>[] = [];

  beforeEach(() => {
    const created = new Map<string, FilesetOutput>();
    createBodies = [];
    server.use(
      http.get(FILESETS_URL, ({ request }) => {
        const name = new URL(request.url).searchParams.get('filter[name]');
        return page(name === null ? [...created.values()] : []);
      }),
      http.get(`${FILESETS_URL}/:name`, ({ params }) => {
        const fileset = created.get(params.name as string);
        return fileset
          ? HttpResponse.json(fileset)
          : HttpResponse.json({ detail: 'not found' }, { status: 404 });
      }),
      http.post(FILESETS_URL, async ({ request }) => {
        const body = (await request.json()) as { name: string };
        createBodies.push(body);
        const fileset = filesetRecord(body.name);
        created.set(body.name, fileset);
        return HttpResponse.json(fileset);
      }),
      http.get(SECRETS_URL, () => page([]))
    );
  });

  it('creates a model-purpose fileset from the New row and selects it', async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(<Host onChange={onChange} />);

    await user.click(screen.getByRole('combobox', { name: 'Model fileset' }));
    await user.click(await screen.findByRole('option', { name: 'New model fileset' }));

    expect(await screen.findByText('New Model Fileset')).toBeInTheDocument();
    const url = screen.getByRole('textbox', { name: 'HuggingFace URL' });
    await user.click(url);
    await user.paste(HF_MODEL_URL);
    await waitFor(() =>
      expect(screen.getByRole('textbox', { name: 'Name' })).toHaveValue('qwen2.5-0.5b-instruct')
    );
    await user.click(screen.getByRole('button', { name: 'Create Model Fileset' }));

    await waitFor(() => expect(onChange).toHaveBeenCalledWith(`${WS}/qwen2.5-0.5b-instruct`));
    expect(createBodies[0]).toMatchObject({
      name: 'qwen2.5-0.5b-instruct',
      purpose: 'model',
      storage: { type: 'huggingface', repo_id: 'Qwen/Qwen2.5-0.5B-Instruct', repo_type: 'model' },
    });
  });
});
