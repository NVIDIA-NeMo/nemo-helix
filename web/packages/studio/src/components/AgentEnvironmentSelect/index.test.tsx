// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { AgentEnvironmentSelect } from '@studio/components/AgentEnvironmentSelect';
import { PLATFORM_BASE_URL } from '@studio/constants/environment';
import { server } from '@studio/mocks/node';
import { renderRoute, screen } from '@studio/tests/util/render';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { useForm } from 'react-hook-form';

const environmentsUrl = `${PLATFORM_BASE_URL}/apis/agents/v2/workspaces/:workspace/environments`;

const Harness = () => {
  const { control } = useForm({ defaultValues: { environment: '' } });
  return (
    <AgentEnvironmentSelect
      workspace="default"
      useControllerProps={{ control, name: 'environment' }}
    />
  );
};

describe('AgentEnvironmentSelect', () => {
  beforeEach(() => {
    vi.stubGlobal(
      'IntersectionObserver',
      class {
        constructor(private readonly callback: IntersectionObserverCallback) {}
        observe() {
          this.callback(
            [{ isIntersecting: true } as IntersectionObserverEntry],
            this as unknown as IntersectionObserver
          );
        }
        unobserve() {}
        disconnect() {}
      }
    );
    server.use(
      http.get(environmentsUrl, ({ request }) => {
        const page = Number(new URL(request.url).searchParams.get('page'));
        return HttpResponse.json({
          data: [{ name: page === 1 ? 'first-page' : 'second-page', workspace: 'default' }],
          pagination: {
            page,
            page_size: 1,
            current_page_size: 1,
            total_pages: 2,
            total_results: 2,
          },
        });
      })
    );
  });

  afterEach(() => vi.unstubAllGlobals());

  it('shows a failed request without a search', async () => {
    server.use(
      http.get(environmentsUrl, () =>
        HttpResponse.json({ detail: 'environments unavailable' }, { status: 500 })
      )
    );
    renderRoute(<Harness />);

    expect(await screen.findByText(/environments unavailable/)).toBeInTheDocument();
  });

  it('offers None and loads environments past the first page', async () => {
    const user = userEvent.setup();
    renderRoute(<Harness />);

    await user.click(await screen.findByRole('combobox', { name: 'Environment' }));

    expect(await screen.findByRole('option', { name: 'None' })).toBeInTheDocument();
    expect(await screen.findByRole('option', { name: 'first-page' })).toBeInTheDocument();
    expect(await screen.findByRole('option', { name: 'second-page' })).toBeInTheDocument();
  });
});
