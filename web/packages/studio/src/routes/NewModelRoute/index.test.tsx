// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { FilesetOutput } from '@nemo/sdk/generated/platform/schema';
import { PLATFORM_BASE_URL } from '@studio/constants/environment';
import { ROUTES } from '@studio/constants/routes';
import { server } from '@studio/mocks/node';
import { NewModelRoute } from '@studio/routes/NewModelRoute';
import { getWorkspaceBaseModelsRoute, getWorkspaceNewModelRoute } from '@studio/routes/utils';
import { renderRoute, screen } from '@studio/tests/util/render';
import { waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { Link, useLocation, useNavigate } from 'react-router';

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

const VisitedPage = ({ label }: { label: string }) => {
  const location = useLocation();
  const navigate = useNavigate();
  return (
    <>
      <p>{label}</p>
      <p data-testid="visited-search">{location.search}</p>
      <button type="button" onClick={() => navigate(-1)}>
        Back
      </button>
    </>
  );
};

const renderPage = (
  modelName = FILESET_NAME,
  history: string | string[] = getWorkspaceNewModelRoute(WS)
) =>
  renderRoute(undefined, {
    history,
    routes: [
      { path: ROUTES.workspace.baseModelsNew, element: <NewModelRoute /> },
      { path: getWorkspaceBaseModelsRoute(WS), element: <VisitedPage label="model catalog" /> },
      {
        path: getWorkspaceBaseModelsRoute(WS, { model: modelName }),
        element: <VisitedPage label="model page" />,
      },
    ],
  });

const pickFileset = async (user: ReturnType<typeof userEvent.setup>) => {
  await user.click(screen.getByRole('combobox', { name: 'Model fileset (optional)' }));
  await user.click(await screen.findByRole('option', { name: new RegExp(FILESET_NAME) }));
};

describe('NewModelRoute', () => {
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
    renderPage('my-model');

    await user.type(screen.getByRole('textbox', { name: 'Name' }), 'my-model');
    await user.click(screen.getByRole('button', { name: 'Create Model' }));

    expect(await screen.findByText('model page')).toBeInTheDocument();
    expect(createBodies).toEqual([{ name: 'my-model' }]);
  });

  it('names the model after the picked fileset', async () => {
    const user = userEvent.setup();
    renderPage();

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
    renderPage();

    await user.click(screen.getByText('Show Advanced Settings'));

    expect(
      screen.getByText(/filled in automatically once the model is served/)
    ).toBeInTheDocument();
    expect(screen.getByText('Hide Advanced Settings')).toBeInTheDocument();
  });

  it('returns to the catalog on cancel without creating anything', async () => {
    const user = userEvent.setup();
    renderPage();

    await user.click(screen.getByRole('button', { name: 'Cancel' }));

    expect(await screen.findByText('model catalog')).toBeInTheDocument();
    expect(createBodies).toEqual([]);
  });

  it("returns to the catalog with the catalog's search and filters", async () => {
    const user = userEvent.setup();
    const catalogSearch = new URLSearchParams({ search: 'llama', capability: 'chat' });
    renderPage(FILESET_NAME, getWorkspaceNewModelRoute(WS, catalogSearch));

    await user.click(screen.getByRole('button', { name: 'Cancel' }));

    expect(await screen.findByText('model catalog')).toBeInTheDocument();
    expect(screen.getByTestId('visited-search')).toHaveTextContent(`?${catalogSearch}`);
  });

  it('does not return to the form on Back after the model is created', async () => {
    const user = userEvent.setup();
    renderPage('my-model', [getWorkspaceBaseModelsRoute(WS), getWorkspaceNewModelRoute(WS)]);

    await user.type(screen.getByRole('textbox', { name: 'Name' }), 'my-model');
    await user.click(screen.getByRole('button', { name: 'Create Model' }));
    await user.click(await screen.findByRole('button', { name: 'Back' }));

    expect(await screen.findByText('model catalog')).toBeInTheDocument();
    expect(screen.queryByRole('textbox', { name: 'Name' })).not.toBeInTheDocument();
  });

  it('stays where the user went when a create finishes after they left', async () => {
    let finishCreate = () => {};
    server.use(
      http.post(MODELS_URL, async ({ request }) => {
        const body = (await request.json()) as Record<string, unknown>;
        await new Promise<void>((resolve) => {
          finishCreate = resolve;
        });
        return HttpResponse.json({ ...body, workspace: WS }, { status: 201 });
      })
    );
    const user = userEvent.setup();
    renderRoute(undefined, {
      history: getWorkspaceNewModelRoute(WS),
      routes: [
        {
          path: ROUTES.workspace.baseModelsNew,
          element: (
            <>
              <NewModelRoute />
              <Link to={getWorkspaceBaseModelsRoute(WS)}>Leave</Link>
            </>
          ),
        },
        { path: getWorkspaceBaseModelsRoute(WS), element: <VisitedPage label="model catalog" /> },
        {
          path: getWorkspaceBaseModelsRoute(WS, { model: 'my-model' }),
          element: <VisitedPage label="model page" />,
        },
      ],
    });

    await user.type(screen.getByRole('textbox', { name: 'Name' }), 'my-model');
    await user.click(screen.getByRole('button', { name: 'Create Model' }));
    await user.click(screen.getByRole('link', { name: 'Leave' }));
    expect(await screen.findByText('model catalog')).toBeInTheDocument();
    finishCreate();

    expect(await screen.findByText('Model my-model was created.')).toBeInTheDocument();
    expect(screen.getByText('model catalog')).toBeInTheDocument();
    expect(screen.queryByText('model page')).not.toBeInTheDocument();
  });

  it('creates a model fileset in the panel, then a model that uses it', async () => {
    const created = { ...fileset, name: 'qwen2.5-0.5b-instruct' };
    let filesetBody: Record<string, unknown> | undefined;
    server.use(
      http.post(FILESETS_URL, async ({ request }) => {
        filesetBody = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json(created, { status: 201 });
      }),
      http.get(`${FILESETS_URL}/:name`, () => HttpResponse.json(created))
    );
    const user = userEvent.setup();
    renderPage(created.name);

    await user.click(screen.getByRole('combobox', { name: 'Model fileset (optional)' }));
    await user.click(await screen.findByRole('option', { name: 'New model fileset' }));
    await user.click(await screen.findByRole('textbox', { name: 'HuggingFace URL' }));
    await user.paste('https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct');
    await user.click(await screen.findByRole('button', { name: 'Create Model Fileset' }));

    await waitFor(() =>
      expect(screen.getByRole('textbox', { name: 'Name' })).toHaveValue(created.name)
    );
    expect(filesetBody).toMatchObject({ name: created.name, purpose: 'model' });
    await user.click(screen.getByRole('button', { name: 'Create Model' }));

    expect(await screen.findByText('model page')).toBeInTheDocument();
    expect(createBodies).toEqual([{ name: created.name, fileset: `${WS}/${created.name}` }]);
  });

  it('keeps a name the user typed when a fileset is picked', async () => {
    const user = userEvent.setup();
    renderPage();

    await user.type(screen.getByRole('textbox', { name: 'Name' }), 'custom-name');
    await pickFileset(user);

    expect(screen.getByRole('textbox', { name: 'Name' })).toHaveValue('custom-name');
  });

  it('shows a taken name on the name field', async () => {
    server.use(
      http.post(MODELS_URL, () => HttpResponse.json({ detail: 'already exists' }, { status: 409 }))
    );
    const user = userEvent.setup();
    renderPage();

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
    renderPage();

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
    renderPage();

    await pickFileset(user);
    await user.click(screen.getByRole('button', { name: 'Create Model' }));

    expect(await screen.findByText('Fileset not found')).toBeInTheDocument();
    expect(screen.queryByText('model page')).not.toBeInTheDocument();
  });
});
