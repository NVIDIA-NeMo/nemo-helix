// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { PLATFORM_BASE_URL } from '@studio/constants/environment';
import { ROUTES } from '@studio/constants/routes';
import { server } from '@studio/mocks/node';
import { CustomizationJobListRoute } from '@studio/routes/CustomizationJobListRoute';
import { TestProviders } from '@studio/tests/util/TestProviders';
import { act, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { createMemoryRouter, type RouteObject } from 'react-router';
import { RouterProvider } from 'react-router/dom';

const flags = vi.hoisted(() => ({ modelDetails: false }));
vi.mock('@studio/constants/environment', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@studio/constants/environment')>()),
  get MODEL_DETAILS_ENABLED() {
    return flags.modelDetails;
  },
}));

vi.mock('@studio/components/CommandPalette/pageCommands', () => ({ usePageCommands: vi.fn() }));

const MODELS_URL = `${PLATFORM_BASE_URL}/apis/models/v2/workspaces/:workspace/models`;
const MODEL_URL = `${MODELS_URL}/:name`;
const JOBS_URL = `${PLATFORM_BASE_URL}/apis/jobs/v2/workspaces/:workspace/jobs`;

const adapter = {
  name: 'grumpy-purple-gorilla',
  workspace: 'ws',
  fileset: 'ws/grumpy-purple-gorilla',
  finetuning_type: 'lora',
  created_at: '2025-01-02T00:00:00Z',
};

/** Fine-tuned itself *and* carrying an adapter — both runs exist and could be linked. */
const fineTunedBase = {
  id: 'm1',
  name: 'qwen3-0.6b-sft',
  workspace: 'ws',
  base_model: 'qwen/qwen3-0.6b',
  finetuning_type: 'all_weights',
  created_at: '2025-01-01T00:00:00Z',
  updated_at: '2025-01-01T00:00:00Z',
  adapters: [adapter],
};

const modelsPage = {
  data: [fineTunedBase],
  pagination: { page: 1, page_size: 30, current_page_size: 1, total_pages: 1, total_results: 1 },
};

/** Each entity resolves to its own run, keyed on the output name in the request. */
const jobsByOutputName: Record<string, string> = {
  'qwen3-0.6b-sft': 'sft-job-123',
  'grumpy-purple-gorilla': 'lora-job-456',
};

vi.mock('@nemo/common/src/components/DataView/StudioDataView', async () => {
  const { studioDataViewMock } = await import('@studio/tests/util');
  return studioDataViewMock();
});

const buildRoutes = (): RouteObject[] => [
  {
    element: <CustomizationJobListRoute />,
    children: [
      { path: ROUTES.workspace.customizationJobList, element: null },
      ...(flags.modelDetails
        ? []
        : [
            { path: ROUTES.workspace.modelDetail, element: null },
            { path: ROUTES.workspace.modelAdapterDetail, element: null },
          ]),
    ],
  },
  ...(flags.modelDetails
    ? [
        { path: ROUTES.workspace.modelDetail, element: <div>model page</div> },
        { path: ROUTES.workspace.modelAdapterDetail, element: <div>adapter page</div> },
      ]
    : []),
  { path: ROUTES.workspace.newCustomizationJob, element: <div>new customization</div> },
];

const renderRouteUnderTest = (initialEntry = '/workspaces/ws/fine-tune/models') => {
  const router = createMemoryRouter(buildRoutes(), { initialEntries: [initialEntry] });
  render(
    <TestProviders>
      <RouterProvider router={router} />
    </TestProviders>
  );
  return { router };
};

const currentUrl = (router: ReturnType<typeof renderRouteUnderTest>['router']) =>
  `${router.state.location.pathname}${router.state.location.search}`;

const jobLinkHrefs = () =>
  screen.queryAllByRole('link', { name: 'View Job Details' }).map((l) => l.getAttribute('href'));

describe('CustomizationJobListRoute job links', () => {
  beforeEach(() => {
    server.use(
      http.get(MODELS_URL, () => HttpResponse.json(modelsPage)),
      http.get(MODEL_URL, () => HttpResponse.json(fineTunedBase)),
      http.get(JOBS_URL, ({ request }) => {
        const outputName = new URL(request.url).searchParams.get('filter[spec.output.name]') ?? '';
        const jobName = jobsByOutputName[outputName];
        return HttpResponse.json({
          data: jobName ? [{ id: `id-${jobName}`, name: jobName }] : [],
          pagination: { page: 1, page_size: 1, total_results: jobName ? 1 : 0, total_pages: 1 },
        });
      })
    );
  });

  it("shows only the adapter's run when an adapter row is opened", async () => {
    const user = userEvent.setup();
    renderRouteUnderTest();

    await user.click(await screen.findByText(adapter.name));

    // The base is itself a fine-tune with its own run, so both links are available. The
    // user asked about the adapter; offering the base's run alongside invites attributing
    // one to the other.
    await waitFor(() => expect(jobLinkHrefs()).toHaveLength(1));
    expect(jobLinkHrefs()[0]).toEqual(expect.stringContaining('lora-job-456'));
    expect(jobLinkHrefs()[0]).not.toEqual(expect.stringContaining('sft-job-123'));
  });

  it("shows the model's own run when a model row is opened", async () => {
    const user = userEvent.setup();
    renderRouteUnderTest();

    await user.click(await screen.findByText(fineTunedBase.name));

    await waitFor(() => expect(jobLinkHrefs()).toHaveLength(1));
    expect(jobLinkHrefs()[0]).toEqual(expect.stringContaining('sft-job-123'));
  });
});

describe('CustomizationJobListRoute panel URL', () => {
  const modelPath = `/workspaces/ws/fine-tune/models/${fineTunedBase.name}`;
  const adapterPath = `${modelPath}/adapters/${adapter.name}`;

  beforeEach(() => {
    server.use(
      http.get(MODELS_URL, () => HttpResponse.json(modelsPage)),
      http.get(MODEL_URL, ({ params }) =>
        params.name === fineTunedBase.name
          ? HttpResponse.json(fineTunedBase)
          : HttpResponse.json({ detail: 'Not found' }, { status: 404 })
      ),
      http.get(JOBS_URL, () =>
        HttpResponse.json({
          data: [],
          pagination: { page: 1, page_size: 1, total_results: 0, total_pages: 1 },
        })
      )
    );
  });

  it('pushes the model and the details tab to the path when a model row is opened', async () => {
    const user = userEvent.setup();
    const { router } = renderRouteUnderTest('/workspaces/ws/fine-tune/models?s=qwen');

    await user.click(await screen.findByText(fineTunedBase.name));

    await waitFor(() => expect(currentUrl(router)).toBe(`${modelPath}/details?s=qwen`));
    expect(router.state.historyAction).toBe('PUSH');
    expect(await screen.findByRole('dialog')).toHaveTextContent(fineTunedBase.name);

    await act(() => router.navigate(-1));
    expect(currentUrl(router)).toBe('/workspaces/ws/fine-tune/models?s=qwen');
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
  });

  it('writes the adapter to the path when an adapter row is opened', async () => {
    const user = userEvent.setup();
    const { router } = renderRouteUnderTest();

    await user.click(await screen.findByText(adapter.name));

    await waitFor(() => expect(currentUrl(router)).toBe(`${adapterPath}/details`));
    expect(await screen.findByRole('dialog')).toHaveTextContent(
      `${fineTunedBase.name} / ${adapter.name}`
    );
  });

  it('opens the panel from a deep link to an adapter', async () => {
    renderRouteUnderTest(`${adapterPath}/details`);

    await waitFor(() =>
      expect(screen.getByRole('dialog')).toHaveTextContent(
        `${fineTunedBase.name} / ${adapter.name}`
      )
    );
  });

  it('redirects a model path without a tab segment to /details and keeps list query params', async () => {
    const { router } = renderRouteUnderTest(`${modelPath}?s=qwen`);

    await waitFor(() => expect(currentUrl(router)).toBe(`${modelPath}/details?s=qwen`));
    expect(router.state.historyAction).toBe('REPLACE');
  });

  it('redirects an unknown adapter tab segment to /details', async () => {
    const { router } = renderRouteUnderTest(`${adapterPath}/unknown`);

    await waitFor(() => expect(currentUrl(router)).toBe(`${adapterPath}/details`));
  });

  it('pushes a tab switch so Back returns to the previous tab', async () => {
    const user = userEvent.setup();
    const { router } = renderRouteUnderTest(`${modelPath}/details?s=qwen`);

    await user.click(await screen.findByRole('radio', { name: 'Chat Playground' }));

    await waitFor(() => expect(currentUrl(router)).toBe(`${modelPath}/chat?s=qwen`));
    expect(router.state.historyAction).toBe('PUSH');

    await act(() => router.navigate(-1));
    expect(currentUrl(router)).toBe(`${modelPath}/details?s=qwen`);
    expect(screen.getByRole('radio', { name: 'Model Details' })).toBeChecked();
  });

  it('pushes the list path when the panel closes so Back reopens it', async () => {
    const user = userEvent.setup();
    const { router } = renderRouteUnderTest(`${modelPath}/chat?s=qwen`);

    const dialog = await screen.findByRole('dialog');
    await user.click(within(dialog).getByRole('button', { name: /close/i }));

    await waitFor(() => expect(currentUrl(router)).toBe('/workspaces/ws/fine-tune/models?s=qwen'));
    expect(router.state.historyAction).toBe('PUSH');

    await act(() => router.navigate(-1));
    expect(currentUrl(router)).toBe(`${modelPath}/chat?s=qwen`);
    expect(await screen.findByRole('radio', { name: 'Chat Playground' })).toBeChecked();
  });

  it('keeps the panel closed when the adapter is not on the model', async () => {
    renderRouteUnderTest(`${modelPath}/adapters/missing-adapter/details`);

    await screen.findByText(fineTunedBase.name);
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
  });
});

describe('CustomizationJobListRoute with the model details flag', () => {
  beforeEach(() => {
    flags.modelDetails = true;
    server.use(http.get(MODELS_URL, () => HttpResponse.json(modelsPage)));
  });

  afterEach(() => {
    flags.modelDetails = false;
  });

  it('opens the model page instead of the side panel', async () => {
    const user = userEvent.setup();
    renderRouteUnderTest();

    await user.click(await screen.findByText(fineTunedBase.name));

    expect(await screen.findByText('model page')).toBeInTheDocument();
  });

  it('opens the adapter page for an adapter row', async () => {
    const user = userEvent.setup();
    renderRouteUnderTest();

    await user.click(await screen.findByText(adapter.name));

    expect(await screen.findByText('adapter page')).toBeInTheDocument();
  });
});

describe('CustomizationJobListRoute palette commands', () => {
  beforeEach(() => {
    server.use(http.get(MODELS_URL, () => HttpResponse.json(modelsPage)));
  });

  it('offers Customize a model, which opens the Create tab', async () => {
    renderRouteUnderTest();
    await screen.findByText(fineTunedBase.name);

    const actions = vi.mocked(usePageCommands).mock.lastCall?.[0] ?? [];
    expect(actions.filter((a) => a.enabled !== false).map((a) => a.id)).toEqual(['create']);

    await act(async () => actions.find((a) => a.id === 'create')!.perform());

    expect(await screen.findByText('new customization')).toBeInTheDocument();
  });
});
