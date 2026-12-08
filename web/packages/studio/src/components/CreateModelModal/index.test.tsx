// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { FilesetOutput } from '@nemo/sdk/generated/platform/schema';
import { CreateModelModal } from '@studio/components/CreateModelModal';
import { PLATFORM_BASE_URL } from '@studio/constants/environment';
import { server } from '@studio/mocks/node';
import { getWorkspaceBaseModelsRoute } from '@studio/routes/utils';
import { renderRoute, screen } from '@studio/tests/util/render';
import { waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';

const WS = 'default';
const FILESETS_URL = `${PLATFORM_BASE_URL}/apis/files/v2/workspaces/:workspace/filesets`;
const SECRETS_URL = `${PLATFORM_BASE_URL}/apis/secrets/v2/workspaces/:workspace/secrets`;
const MODELS_URL = `${PLATFORM_BASE_URL}/apis/models/v2/workspaces/:workspace/models`;
const FILESET_NAME = 'llama-weights';

const fileset = {
  id: `fs-${FILESET_NAME}`,
  name: FILESET_NAME,
  workspace: WS,
  description: '',
  purpose: 'model',
  storage: { type: 'local' },
  metadata: {},
  custom_fields: {},
  project: WS,
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-01T00:00:00Z',
} as FilesetOutput;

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

const renderModal = (modelName = FILESET_NAME) => {
  const onClose = vi.fn();
  renderRoute(undefined, {
    history: '/start',
    routes: [
      {
        path: '/start',
        element: <CreateModelModal open workspace={WS} onClose={onClose} />,
      },
      {
        path: getWorkspaceBaseModelsRoute(WS, { model: modelName }),
        element: <p>model page</p>,
      },
    ],
  });
  return { onClose };
};

const pickFileset = async (user: ReturnType<typeof userEvent.setup>) => {
  await user.click(screen.getByRole('combobox', { name: 'Model fileset (optional)' }));
  await user.click(await screen.findByRole('option', { name: new RegExp(FILESET_NAME) }));
};

describe('CreateModelModal', () => {
  let createBodies: Record<string, unknown>[] = [];

  beforeEach(() => {
    createBodies = [];
    server.use(
      http.get(FILESETS_URL, () => page([fileset])),
      http.get(`${FILESETS_URL}/:name`, () => HttpResponse.json(fileset)),
      http.get(SECRETS_URL, () => page([])),
      http.post(MODELS_URL, async ({ request }) => {
        const body = (await request.json()) as Record<string, unknown>;
        createBodies.push(body);
        return HttpResponse.json({ ...body, workspace: WS }, { status: 201 });
      })
    );
  });

  it('creates a model from a name alone and opens it', async () => {
    const user = userEvent.setup();
    renderModal('my-model');

    await user.type(screen.getByRole('textbox', { name: 'Name' }), 'my-model');
    await user.click(screen.getByRole('button', { name: 'Create Model' }));

    expect(await screen.findByText('model page')).toBeInTheDocument();
    expect(createBodies).toEqual([{ name: 'my-model' }]);
  });

  it('names the model after the picked fileset', async () => {
    const user = userEvent.setup();
    renderModal();

    await pickFileset(user);

    await waitFor(() =>
      expect(screen.getByRole('textbox', { name: 'Name' })).toHaveValue(FILESET_NAME)
    );
    await user.click(screen.getByRole('button', { name: 'Create Model' }));

    expect(await screen.findByText('model page')).toBeInTheDocument();
    expect(createBodies).toEqual([{ name: FILESET_NAME, fileset: `${WS}/${FILESET_NAME}` }]);
  });

  it('explains that blank metadata is filled in once the model is served', async () => {
    const user = userEvent.setup();
    renderModal();

    await user.click(screen.getByText('Advanced'));

    expect(
      screen.getByText(/filled in automatically once the model is served/)
    ).toBeInTheDocument();
  });

  it('creates a model fileset in place and selects it', async () => {
    const created = { ...fileset, name: 'new-weights' };
    let filesetBody: Record<string, unknown> | undefined;
    server.use(
      http.post(FILESETS_URL, async ({ request }) => {
        filesetBody = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json(created, { status: 201 });
      }),
      http.get(`${FILESETS_URL}/:name`, () => HttpResponse.json(created))
    );
    const user = userEvent.setup();
    renderModal('new-weights');

    await user.click(screen.getByRole('combobox', { name: 'Model fileset (optional)' }));
    await user.click(await screen.findByRole('option', { name: /new model fileset/i }));
    const filesetDialog = await screen.findByRole('dialog', { name: 'Create Model Fileset' });
    await user.type(within(filesetDialog).getByRole('textbox', { name: /^name$/i }), 'new-weights');
    await user.click(within(filesetDialog).getByRole('button', { name: 'Create Model Fileset' }));

    await waitFor(() =>
      expect(screen.getByRole('textbox', { name: 'Name' })).toHaveValue('new-weights')
    );
    expect(filesetBody).toMatchObject({ name: 'new-weights', purpose: 'model' });
    await user.click(screen.getByRole('button', { name: 'Create Model' }));

    expect(await screen.findByText('model page')).toBeInTheDocument();
    expect(createBodies).toEqual([{ name: 'new-weights', fileset: `${WS}/new-weights` }]);
  });

  it('keeps a name the user typed when a fileset is picked', async () => {
    const user = userEvent.setup();
    renderModal();

    await user.type(screen.getByRole('textbox', { name: 'Name' }), 'custom-name');
    await pickFileset(user);

    expect(screen.getByRole('textbox', { name: 'Name' })).toHaveValue('custom-name');
  });

  it('shows a taken name on the name field', async () => {
    server.use(
      http.post(MODELS_URL, () => HttpResponse.json({ detail: 'already exists' }, { status: 409 }))
    );
    const user = userEvent.setup();
    renderModal();

    await user.type(screen.getByRole('textbox', { name: 'Name' }), 'taken');
    await user.click(screen.getByRole('button', { name: 'Create Model' }));

    expect(
      await screen.findByText('A model named taken already exists in the default workspace')
    ).toBeInTheDocument();
    expect(screen.queryByText('model page')).not.toBeInTheDocument();
  });

  it('shows a bad request unrelated to the fileset as a form error', async () => {
    server.use(
      http.post(MODELS_URL, () =>
        HttpResponse.json({ detail: 'Invalid prompt settings' }, { status: 400 })
      )
    );
    const user = userEvent.setup();
    renderModal();

    await pickFileset(user);
    await user.click(screen.getByRole('button', { name: 'Create Model' }));

    expect(await screen.findByText('Invalid prompt settings')).toBeInTheDocument();
    expect(screen.getByRole('combobox', { name: 'Model fileset (optional)' })).not.toHaveAttribute(
      'aria-invalid',
      'true'
    );
  });

  it('shows a rejected fileset on the fileset field', async () => {
    server.use(
      http.post(MODELS_URL, () =>
        HttpResponse.json({ detail: 'Fileset not found' }, { status: 400 })
      )
    );
    const user = userEvent.setup();
    renderModal();

    await pickFileset(user);
    await user.click(screen.getByRole('button', { name: 'Create Model' }));

    expect(await screen.findByText('Fileset not found')).toBeInTheDocument();
    expect(screen.queryByText('model page')).not.toBeInTheDocument();
  });
});
