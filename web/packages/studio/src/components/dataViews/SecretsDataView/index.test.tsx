// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ENTITY_EMPTY_STATES } from '@nemo/common/src/components/EntityEmptyState/registry';
import { SecretsDataView } from '@studio/components/dataViews/SecretsDataView';
import { PLATFORM_BASE_URL } from '@studio/constants/environment';
import { server } from '@studio/mocks/node';
import { XL_SELECTOR_TIMEOUT } from '@studio/tests/util/constants';
import { menuFor } from '@studio/tests/util/menuFor';
import { TestProviders } from '@studio/tests/util/TestProviders';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent, { type UserEvent } from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { MemoryRouter } from 'react-router';

const workspace = 'default';

const secretsUrl = `${PLATFORM_BASE_URL}/apis/secrets/v2/workspaces/${workspace}/secrets`;
const firstSecret = 'openai-api-key';
const secondSecret = 'anthropic-api-key';
const remainingSecret = 'huggingface-token';
const conflictDetail = 'This secret is still in use.';

const deferDelete = (name: string) => {
  let resolve!: (response: Response) => void;
  const promise = new Promise<Response>((resolveResponse) => {
    resolve = resolveResponse;
  });
  server.use(http.delete(`${secretsUrl}/${name}`, () => promise));
  return resolve;
};

const conflict = () => HttpResponse.json({ detail: conflictDetail }, { status: 409 });

const serveSecrets = (names: string[]) => {
  server.use(
    http.get(secretsUrl, () =>
      HttpResponse.json({
        data: names.map((name) => ({
          name,
          workspace,
          description: name === remainingSecret ? 'Updated by the server' : undefined,
        })),
        pagination: {
          page: 1,
          page_size: 25,
          current_page_size: names.length,
          total_pages: 1,
          total_results: names.length,
        },
      })
    )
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
      confirmation,
      'Confirmation should close before DELETE responds'
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText(name),
      'Selected secret should disappear before DELETE responds'
    ).not.toBeInTheDocument();
  });
};

const expectConflictToast = async () => {
  expect(await screen.findByTestId('mock-toast-error')).toHaveTextContent(conflictDetail);
};

const renderComponent = (props?: { onCreate?: () => void }) => {
  return render(
    <MemoryRouter>
      <TestProviders>
        <SecretsDataView workspace={workspace} {...props} />
      </TestProviders>
    </MemoryRouter>
  );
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
      const respond = deferDelete(firstSecret);
      const { unmount } = renderComponent();
      try {
        await confirmPendingDelete(user, firstSecret);
        expect(screen.getByText(secondSecret)).toBeVisible();
        expect(screen.getByText(remainingSecret)).toBeVisible();

        serveSecrets([secondSecret, remainingSecret]);
        respond(new HttpResponse(null, { status: 200 }));

        expect(await screen.findByText('Updated by the server')).toBeVisible();
        expect(screen.queryByText(firstSecret)).not.toBeInTheDocument();
        expect(screen.getByText(secondSecret)).toBeVisible();
        expect(screen.getByText(remainingSecret)).toBeVisible();
      } finally {
        unmount();
        respond(new HttpResponse(null, { status: 200 }));
      }
    });

    it('closes confirmation and hides only the selected secret before a 409 restores it', async () => {
      const user = userEvent.setup();
      const respond = deferDelete(firstSecret);
      const { unmount } = renderComponent();
      try {
        await confirmPendingDelete(user, firstSecret);
        expect(screen.getByText(secondSecret)).toBeVisible();
        expect(screen.getByText(remainingSecret)).toBeVisible();

        respond(conflict());

        expect(await screen.findByText(firstSecret)).toBeVisible();
        await expectConflictToast();
        expect(
          within(screen.getByTestId('mock-toast-container')).getAllByTestId(/^mock-toast-/)
        ).toHaveLength(1);
      } finally {
        unmount();
        respond(conflict());
      }
    });

    it('hides a pending secret without letting its rejection close a newer confirmation', async () => {
      const user = userEvent.setup();
      const rejectFirst = deferDelete(firstSecret);
      const respondToSecond = deferDelete(secondSecret);
      const { unmount } = renderComponent();
      try {
        await confirmPendingDelete(user, firstSecret);
        const secondDialog = await openDeleteConfirmation(user, secondSecret);

        rejectFirst(conflict());

        expect(await screen.findByText(firstSecret)).toBeInTheDocument();
        await expectConflictToast();
        expect(secondDialog).toBeVisible();
        await confirmPendingDelete(user, secondSecret, secondDialog);

        serveSecrets([firstSecret, remainingSecret]);
        respondToSecond(new HttpResponse(null, { status: 200 }));

        expect(await screen.findByText('Updated by the server')).toBeVisible();
        expect(screen.queryByText(secondSecret)).not.toBeInTheDocument();
      } finally {
        unmount();
        rejectFirst(conflict());
        respondToSecond(new HttpResponse(null, { status: 200 }));
      }
    });

    it('hides both pending secrets and does not restore a successful delete when the other fails', async () => {
      const user = userEvent.setup();
      const rejectFirst = deferDelete(firstSecret);
      const respondToSecond = deferDelete(secondSecret);
      const { unmount } = renderComponent();
      try {
        await confirmPendingDelete(user, firstSecret);
        await confirmPendingDelete(user, secondSecret);

        serveSecrets([firstSecret, remainingSecret]);
        respondToSecond(new HttpResponse(null, { status: 200 }));
        expect(await screen.findByText('Updated by the server')).toBeVisible();
        expect(screen.queryByText(firstSecret)).not.toBeInTheDocument();

        rejectFirst(conflict());

        expect(await screen.findByText(firstSecret)).toBeVisible();
        await expectConflictToast();
        expect(screen.queryByText(secondSecret)).not.toBeInTheDocument();
        expect(screen.getByText(remainingSecret)).toBeVisible();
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
          HttpResponse.json({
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
          HttpResponse.json({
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
