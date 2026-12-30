// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ENTITY_EMPTY_STATES } from '@nemo/common/src/components/EntityEmptyState/registry';
import { DEFAULT_WORKSPACE } from '@nemo/common/src/models/constants';
import type { HelixSecretResponsesPage } from '@nemo/sdk/generated/platform/schema';
import { SecretsDataView } from '@studio/components/dataViews/SecretsDataView';
import { PLATFORM_BASE_URL } from '@studio/constants/environment';
import { holdResponse } from '@studio/mocks/holdResponse';
import { server } from '@studio/mocks/node';
import { XL_SELECTOR_TIMEOUT } from '@studio/tests/util/constants';
import { menuFor } from '@studio/tests/util/menuFor';
import { TestProviders } from '@studio/tests/util/TestProviders';
import { act, render, screen, waitFor, within } from '@testing-library/react';
import userEvent, { type UserEvent } from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { createMemoryRouter } from 'react-router';
import { RouterProvider } from 'react-router/dom';

const SECRETS_URL = `${PLATFORM_BASE_URL}/apis/secrets/v2/workspaces/${DEFAULT_WORKSPACE}/secrets`;
const FIRST_SECRET = 'openai-api-key';
const SECOND_SECRET = 'anthropic-api-key';
const REMAINING_SECRET = 'huggingface-token';
const CONFLICT_DETAIL = 'This secret is still in use.';

const deferDelete = (name: string) => {
  const { gate, release } = holdResponse<Response>();
  server.use(http.delete(`${SECRETS_URL}/${name}`, () => gate));
  return release;
};

const conflict = () => HttpResponse.json({ detail: CONFLICT_DETAIL }, { status: 409 });

const secretPage = (names: string[], page = 1, pageSize = 25, total = names.length) =>
  HttpResponse.json<HelixSecretResponsesPage>({
    data: names.map((name) => ({
      name,
      workspace: DEFAULT_WORKSPACE,
      description: name === REMAINING_SECRET ? 'Updated by the server' : undefined,
    })),
    pagination: {
      page,
      page_size: pageSize,
      current_page_size: names.length,
      total_pages: Math.ceil(total / pageSize),
      total_results: total,
    },
  });

const serveSecrets = (names: string[]) => {
  server.use(http.get(SECRETS_URL, () => secretPage(names)));
};

const firstPageSecrets = Array.from({ length: 10 }, (_, index) => `survivor-${index + 1}`);

const servePagedSecrets = (getFinalPage: () => string[]) => {
  server.use(
    http.get(SECRETS_URL, ({ request }) => {
      const search = new URL(request.url).searchParams;
      const page = Number(search.get('page'));
      const pageSize = Number(search.get('page_size'));
      const names = [...firstPageSecrets, ...getFinalPage()];
      const start = (page - 1) * pageSize;
      return secretPage(names.slice(start, start + pageSize), page, pageSize, names.length);
    })
  );
};

const openDeleteConfirmation = async (user: UserEvent, name: string) => {
  const row = await screen.findByRole(
    'row',
    { name: new RegExp(name) },
    { timeout: XL_SELECTOR_TIMEOUT }
  );
  const trigger = within(row).getByRole('button', { name: 'Open quick actions menu' });
  await user.click(trigger);
  await user.click(within(menuFor(trigger)).getByRole('menuitem', { name: 'Delete' }));
  return screen.findByRole('dialog', { name: `Delete secret '${name}'?` });
};

const confirmPendingDelete = async (user: UserEvent, name: string, dialog?: HTMLElement) => {
  const confirmation = dialog ?? (await openDeleteConfirmation(user, name));
  await user.click(within(confirmation).getByRole('button', { name: 'Delete Secret' }));
  await waitFor(() => {
    expect(
      screen.queryByRole('dialog', { name: `Delete secret '${name}'?` }),
      'Confirmation should close before DELETE responds'
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText(name),
      'Selected secret should disappear before DELETE responds'
    ).not.toBeInTheDocument();
  });
};

const expectConflictToast = async () => {
  expect(await screen.findByTestId('mock-toast-error')).toHaveTextContent(CONFLICT_DETAIL);
};

const renderComponent = (props?: { onCreate?: () => void }, initialEntry = '/') => {
  const router = createMemoryRouter(
    [{ path: '/', element: <SecretsDataView workspace={DEFAULT_WORKSPACE} {...props} /> }],
    { initialEntries: [initialEntry] }
  );
  return {
    router,
    ...render(
      <TestProviders>
        <RouterProvider router={router} />
      </TestProviders>
    ),
  };
};

describe('SecretsDataView', () => {
  it('shows Edit and Delete, with Delete styled as danger, and opens the delete modal', async () => {
    const user = userEvent.setup();
    renderComponent();

    await screen.findByText('openai-api-key', undefined, { timeout: XL_SELECTOR_TIMEOUT });
    const trigger = screen.getAllByRole('button', { name: 'Open quick actions menu' })[0];
    await user.click(trigger);

    const menu = menuFor(trigger);
    const items = within(menu).getAllByTestId('quick-actions-menu-item');
    expect(items.map((item) => item.textContent)).toEqual(['Edit', 'Delete']);
    expect(items.at(-1)).toHaveClass('nv-menu-item--danger');

    await user.click(within(menu).getByRole('menuitem', { name: 'Delete' }));
    expect(
      await screen.findByRole('heading', { name: "Delete secret 'openai-api-key'?" })
    ).toBeInTheDocument();
  });

  describe('Optimistic deletion', () => {
    it('closes confirmation and hides only the selected secret before DELETE succeeds', async () => {
      const user = userEvent.setup();
      const respond = deferDelete(FIRST_SECRET);
      const { unmount } = renderComponent();
      try {
        await confirmPendingDelete(user, FIRST_SECRET);
        expect(screen.getByText(SECOND_SECRET)).toBeVisible();
        expect(screen.getByText(REMAINING_SECRET)).toBeVisible();

        serveSecrets([SECOND_SECRET, REMAINING_SECRET]);
        respond(new HttpResponse(null, { status: 200 }));

        expect(await screen.findByText('Updated by the server')).toBeVisible();
        expect(screen.queryByText(FIRST_SECRET)).not.toBeInTheDocument();
        expect(screen.getByText(SECOND_SECRET)).toBeVisible();
        expect(screen.getByText(REMAINING_SECRET)).toBeVisible();
      } finally {
        unmount();
        respond(new HttpResponse(null, { status: 200 }));
      }
    });

    it('closes confirmation and hides only the selected secret before a 409 restores it', async () => {
      const user = userEvent.setup();
      const respond = deferDelete(FIRST_SECRET);
      const { unmount } = renderComponent();
      try {
        await confirmPendingDelete(user, FIRST_SECRET);
        expect(screen.getByText(SECOND_SECRET)).toBeVisible();
        expect(screen.getByText(REMAINING_SECRET)).toBeVisible();

        respond(conflict());

        expect(await screen.findByText(FIRST_SECRET)).toBeVisible();
        await expectConflictToast();
        expect(
          within(screen.getByTestId('mock-toast-container')).getAllByTestId(/^mock-toast-/)
        ).toHaveLength(1);
      } finally {
        unmount();
        respond(conflict());
      }
    });

    it('keeps restored and unaffected secrets visible during a rejected delete reconciliation', async () => {
      const user = userEvent.setup();
      const respondToDelete = deferDelete(FIRST_SECRET);
      const reconciliation = holdResponse<Response>();
      const { unmount } = renderComponent();
      try {
        await confirmPendingDelete(user, FIRST_SECRET);
        server.use(
          http.get(SECRETS_URL, () => {
            reconciliation.started();
            return reconciliation.gate;
          })
        );
        respondToDelete(conflict());

        await expectConflictToast();
        await waitFor(() => expect(reconciliation.started).toHaveBeenCalled());
        for (const name of [FIRST_SECRET, SECOND_SECRET, REMAINING_SECRET]) {
          const secret = screen.queryByText(name);
          expect(
            secret,
            `Secret '${name}' should remain visible while the reconciliation GET is pending`
          ).not.toBeNull();
          expect(secret).toBeVisible();
        }
      } finally {
        unmount();
        respondToDelete(conflict());
        reconciliation.release(secretPage([FIRST_SECRET, SECOND_SECRET, REMAINING_SECRET]));
      }
    });

    it('returns to the previous page before deleting the final page’s only secret succeeds', async () => {
      const user = userEvent.setup();
      const respond = deferDelete(FIRST_SECRET);
      let deleted = false;
      servePagedSecrets(() => (deleted ? [] : [FIRST_SECRET]));
      const { unmount } = renderComponent(undefined, '/?page=2&page_size=10');
      try {
        await confirmPendingDelete(user, FIRST_SECRET);
        expect(await screen.findByText('survivor-1')).toBeVisible();

        deleted = true;
        respond(new HttpResponse(null, { status: 200 }));
      } finally {
        unmount();
        respond(new HttpResponse(null, { status: 200 }));
      }
    });

    it('steps back when concurrent deletes empty the final page and stays there on failure', async () => {
      const user = userEvent.setup();
      const rejectFirst = deferDelete(FIRST_SECRET);
      const rejectSecond = deferDelete(SECOND_SECRET);
      servePagedSecrets(() => [FIRST_SECRET, SECOND_SECRET]);
      const { unmount } = renderComponent(undefined, '/?page=2&page_size=10');
      try {
        await confirmPendingDelete(user, FIRST_SECRET);
        expect(screen.getByText(SECOND_SECRET)).toBeVisible();
        await confirmPendingDelete(user, SECOND_SECRET);
        expect(await screen.findByText('survivor-1')).toBeVisible();

        rejectSecond(conflict());
        await expectConflictToast();
        expect(screen.getByText('survivor-1')).toBeVisible();
        expect(screen.queryByText(SECOND_SECRET)).not.toBeInTheDocument();
      } finally {
        unmount();
        rejectFirst(conflict());
        rejectSecond(conflict());
      }
    });

    it('does not step back when another server row is hidden by search', async () => {
      const user = userEvent.setup();
      const reject = deferDelete(FIRST_SECRET);
      servePagedSecrets(() => [FIRST_SECRET, SECOND_SECRET]);
      const { router, unmount } = renderComponent(
        undefined,
        `/?page=2&page_size=10&s=${FIRST_SECRET}`
      );
      try {
        await screen.findByText(FIRST_SECRET);
        expect(screen.queryByText(SECOND_SECRET)).not.toBeInTheDocument();
        await confirmPendingDelete(user, FIRST_SECRET);
        expect(new URLSearchParams(router.state.location.search).get('page')).toBe('2');

        reject(conflict());
        expect(await screen.findByText(FIRST_SECRET)).toBeVisible();
      } finally {
        unmount();
        reject(conflict());
      }
    });

    it('does not step back based on placeholder data while another page size is loading', async () => {
      const user = userEvent.setup();
      const reject = deferDelete(FIRST_SECRET);
      const nextPage = holdResponse<Response>();
      servePagedSecrets(() => [FIRST_SECRET]);
      const { router, unmount } = renderComponent(undefined, '/?page=2&page_size=10');
      try {
        const dialog = await openDeleteConfirmation(user, FIRST_SECRET);
        server.use(
          http.get(SECRETS_URL, () => {
            nextPage.started();
            return nextPage.gate;
          })
        );
        await act(async () => router.navigate('/?page=2&page_size=25'));
        await waitFor(() => expect(nextPage.started).toHaveBeenCalled());
        await confirmPendingDelete(user, FIRST_SECRET, dialog);
        expect(new URLSearchParams(router.state.location.search).get('page')).toBe('2');
      } finally {
        unmount();
        nextPage.release(secretPage([SECOND_SECRET], 2, 25, 26));
        reject(conflict());
      }
    });

    it('returns to the last valid page when the server reports a stale page number', async () => {
      servePagedSecrets(() => []);
      renderComponent(undefined, '/?page=3&page_size=10');

      expect(await screen.findByText('survivor-1')).toBeVisible();
    });

    it('hides a pending secret without letting its rejection close a newer confirmation', async () => {
      const user = userEvent.setup();
      const rejectFirst = deferDelete(FIRST_SECRET);
      const respondToSecond = deferDelete(SECOND_SECRET);
      const { unmount } = renderComponent();
      try {
        await confirmPendingDelete(user, FIRST_SECRET);
        const secondDialog = await openDeleteConfirmation(user, SECOND_SECRET);

        rejectFirst(conflict());

        expect(await screen.findByText(FIRST_SECRET)).toBeInTheDocument();
        await expectConflictToast();
        expect(secondDialog).toBeVisible();
        await confirmPendingDelete(user, SECOND_SECRET, secondDialog);

        serveSecrets([FIRST_SECRET, REMAINING_SECRET]);
        respondToSecond(new HttpResponse(null, { status: 200 }));

        expect(await screen.findByText('Updated by the server')).toBeVisible();
        expect(screen.queryByText(SECOND_SECRET)).not.toBeInTheDocument();
      } finally {
        unmount();
        rejectFirst(conflict());
        respondToSecond(new HttpResponse(null, { status: 200 }));
      }
    });

    it('hides both pending secrets and does not restore a successful delete when the other fails', async () => {
      const user = userEvent.setup();
      const rejectFirst = deferDelete(FIRST_SECRET);
      const respondToSecond = deferDelete(SECOND_SECRET);
      const { unmount } = renderComponent();
      try {
        await confirmPendingDelete(user, FIRST_SECRET);
        await confirmPendingDelete(user, SECOND_SECRET);

        serveSecrets([FIRST_SECRET, REMAINING_SECRET]);
        respondToSecond(new HttpResponse(null, { status: 200 }));
        expect(await screen.findByText('Updated by the server')).toBeVisible();
        expect(screen.queryByText(FIRST_SECRET)).not.toBeInTheDocument();

        rejectFirst(conflict());

        expect(await screen.findByText(FIRST_SECRET)).toBeVisible();
        await expectConflictToast();
        expect(screen.queryByText(SECOND_SECRET)).not.toBeInTheDocument();
        expect(screen.getByText(REMAINING_SECRET)).toBeVisible();
      } finally {
        unmount();
        rejectFirst(conflict());
        respondToSecond(new HttpResponse(null, { status: 200 }));
      }
    });
  });

  describe('Data display', () => {
    it('displays secrets from the API', async () => {
      renderComponent();

      expect(
        await screen.findByText('openai-api-key', undefined, { timeout: XL_SELECTOR_TIMEOUT })
      ).toBeInTheDocument();

      expect(screen.getByText('anthropic-api-key')).toBeInTheDocument();
      expect(screen.getByText('huggingface-token')).toBeInTheDocument();
    });

    it('displays secret descriptions', async () => {
      renderComponent();

      expect(
        await screen.findByText('openai-api-key', undefined, { timeout: XL_SELECTOR_TIMEOUT })
      ).toBeInTheDocument();

      expect(screen.getByText('OpenAI API key for GPT-4 integration')).toBeInTheDocument();
    });

    it('displays search placeholder', async () => {
      renderComponent();

      expect(
        await screen.findByPlaceholderText('Search Secrets...', undefined, {
          timeout: XL_SELECTOR_TIMEOUT,
        })
      ).toBeInTheDocument();
    });
  });

  describe('Empty state', () => {
    it('displays empty state when no secrets exist', async () => {
      server.use(
        http.get(`${PLATFORM_BASE_URL}/apis/secrets/v2/workspaces/:workspace/secrets`, () =>
          HttpResponse.json<HelixSecretResponsesPage>({
            data: [],
            pagination: {
              page: 1,
              page_size: 25,
              current_page_size: 0,
              total_pages: 0,
              total_results: 0,
            },
          })
        )
      );

      renderComponent({ onCreate: () => {} });

      expect(
        await screen.findByText(ENTITY_EMPTY_STATES.secrets.heading, undefined, {
          timeout: XL_SELECTOR_TIMEOUT,
        })
      ).toBeInTheDocument();

      expect(screen.getByText(ENTITY_EMPTY_STATES.secrets.subheading)).toBeInTheDocument();
      expect(
        screen.getByRole('button', { name: ENTITY_EMPTY_STATES.secrets.createAction?.label })
      ).toBeInTheDocument();
    });

    it('invokes onCreate when the create button is clicked', async () => {
      const user = userEvent.setup();
      const onCreate = vi.fn();

      server.use(
        http.get(`${PLATFORM_BASE_URL}/apis/secrets/v2/workspaces/:workspace/secrets`, () =>
          HttpResponse.json<HelixSecretResponsesPage>({
            data: [],
            pagination: {
              page: 1,
              page_size: 25,
              current_page_size: 0,
              total_pages: 0,
              total_results: 0,
            },
          })
        )
      );

      renderComponent({ onCreate });

      const createButton = await screen.findByRole(
        'button',
        { name: ENTITY_EMPTY_STATES.secrets.createAction?.label },
        { timeout: XL_SELECTOR_TIMEOUT }
      );
      await user.click(createButton);

      expect(onCreate).toHaveBeenCalledTimes(1);
    });
  });

  describe('Search', () => {
    it('filters secrets by name when searching', async () => {
      const user = userEvent.setup();
      renderComponent();

      expect(
        await screen.findByText('openai-api-key', undefined, { timeout: XL_SELECTOR_TIMEOUT })
      ).toBeInTheDocument();

      const searchInput = screen.getByPlaceholderText('Search Secrets...');
      await user.type(searchInput, 'openai');

      await waitFor(() => {
        expect(screen.queryByText('anthropic-api-key')).not.toBeInTheDocument();
        expect(screen.queryByText('huggingface-token')).not.toBeInTheDocument();
      });
    });

    it('shows no-results empty state when search has no matches', async () => {
      const user = userEvent.setup();
      renderComponent();

      expect(
        await screen.findByText('openai-api-key', undefined, { timeout: XL_SELECTOR_TIMEOUT })
      ).toBeInTheDocument();

      const searchInput = screen.getByPlaceholderText('Search Secrets...');
      await user.type(searchInput, 'nonexistent-secret-name');

      expect(
        await screen.findByText('No results found', undefined, { timeout: XL_SELECTOR_TIMEOUT })
      ).toBeInTheDocument();

      expect(
        screen.getByText('No items match your current search or filters.')
      ).toBeInTheDocument();
      expect(screen.getByRole('button', { name: 'Clear Filters' })).toBeInTheDocument();
    });
  });
});
