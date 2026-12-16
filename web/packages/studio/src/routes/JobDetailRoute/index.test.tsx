// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { DEFAULT_WORKSPACE } from '@nemo/common/src/models/constants';
import { getJobsGetJobQueryKey } from '@nemo/sdk/generated/platform/jobs';
import type { HelixJobStepWithContext } from '@nemo/sdk/generated/platform/schema';
import { PLATFORM_BASE_URL } from '@studio/constants/environment';
import { ROUTES } from '@studio/constants/routes';
import { server } from '@studio/mocks/node';
import { JobDetailRoute } from '@studio/routes/JobDetailRoute';
import { act, fireEvent, renderRoute, screen, waitFor } from '@studio/tests/util/render';
import { QueryCache } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';

const JOB_NAME = 'evaluation';
const JOB_URL = `${PLATFORM_BASE_URL}/apis/jobs/v2/workspaces/${DEFAULT_WORKSPACE}/jobs/${JOB_NAME}`;
const ATTEMPT_STEPS = `${JOB_URL}/attempts/:attempt/steps`;
const PROVIDER_URL = 'http://compute.example/jobs/job-1';
const makeStep = (
  id: string,
  name: string,
  attempt: string,
  details: Record<string, unknown> = {}
): HelixJobStepWithContext => ({
  id,
  name,
  job: JOB_NAME,
  attempt_id: attempt,
  fileset: 'results',
  workspace: DEFAULT_WORKSPACE,
  status: 'completed',
  status_details: details,
});

const renderJob = (
  pages: HelixJobStepWithContext[][],
  status = 'completed',
  queryCache?: QueryCache
) => {
  const attemptIds = [...new Set(pages.flat().map((step) => step.attempt_id))];
  if (!attemptIds.length) {
    attemptIds.push('attempt-1');
  }
  server.use(
    http.get(JOB_URL, () =>
      HttpResponse.json({
        id: JOB_NAME,
        attempt_id: attemptIds.at(-1),
        name: JOB_NAME,
        status,
        workspace: DEFAULT_WORKSPACE,
      })
    ),
    http.get(`${JOB_URL}/results`, () => HttpResponse.json({ data: [] })),
    http.get(`${JOB_URL}/attempts`, ({ request }) => {
      const page = Number(new URL(request.url).searchParams.get('page') ?? 1);
      return HttpResponse.json({
        data: [{ id: attemptIds[page - 1] }],
        pagination: { total_pages: attemptIds.length },
      });
    }),
    http.get(ATTEMPT_STEPS, ({ request, params }) => {
      const page = Number(new URL(request.url).searchParams.get('page') ?? 1);
      return HttpResponse.json({
        data: pages[page - 1].filter((step) => step.attempt_id === params.attempt),
        pagination: { page, total_pages: pages.length },
      });
    })
  );
  return renderRoute(undefined, {
    history: `/workspaces/${DEFAULT_WORKSPACE}/jobs/${JOB_NAME}`,
    routes: [{ path: ROUTES.workspace.jobDetail, element: <JobDetailRoute /> }],
    testProviderOptions: { queryClientConfig: { queryCache } },
  });
};

describe('JobDetailRoute backend links', () => {
  it.each(['completed', 'error', 'cancelled'])('shows backend links on %s jobs', async (status) => {
    renderJob(
      [
        [
          makeStep('step-1', 'evaluate', 'attempt-1', {
            links: [{ label: 'Provider job', url: PROVIDER_URL }],
          }),
        ],
      ],
      status
    );
    const link = await screen.findByRole('link', { name: /Provider job.*evaluate/ });
    expect(link).toHaveAttribute('href', PROVIDER_URL);
    expect(link).toHaveTextContent('compute.example');
    expect(screen.getByText('Links from step status')).toBeInTheDocument();
    expect(link).toHaveAttribute('target', '_blank');
    expect(link).toHaveAttribute('rel', 'noopener noreferrer');
  });

  it('shows multiple links from different backends without requiring every step to have links', async () => {
    renderJob([
      [
        makeStep('step-1', 'prepare', 'attempt-1'),
        makeStep('step-2', 'evaluate', 'attempt-1', {
          links: [
            { label: 'Provider job', url: PROVIDER_URL },
            { label: 'Provider logs', url: 'https://logs.example/jobs/job-1' },
          ],
        }),
        makeStep('step-3', 'publish', 'attempt-1', {
          links: [{ label: 'Batch task', url: 'https://batch.example/tasks/task-1' }],
        }),
      ],
    ]);
    expect(await screen.findByRole('link', { name: /Batch task.*publish/ })).toHaveAttribute(
      'href',
      'https://batch.example/tasks/task-1'
    );
    expect(screen.getByRole('link', { name: /Provider job.*evaluate/ })).toHaveAttribute(
      'href',
      PROVIDER_URL
    );
    expect(screen.getByRole('link', { name: /Provider logs.*evaluate/ })).toHaveAttribute(
      'href',
      'https://logs.example/jobs/job-1'
    );
  });

  it('ignores malformed metadata and unsafe URLs while keeping valid links', async () => {
    renderJob([
      [
        makeStep('step-1', 'prepare', 'attempt-1', { links: { label: 'Invalid shape' } }),
        makeStep('step-2', 'evaluate', 'attempt-1', {
          links: [
            null,
            { label: ' ', url: 'https://blank.example/' },
            { url: 'https://unlabelled.example/' },
            { label: 'Invalid URL type', url: ['https://coercible.example/'] },
            { label: 'Invalid scheme', url: 'javascript:alert(1)' },
            { label: 'Credentials', url: 'https://viewer@example.test/' },
            { label: 'Valid', url: 'https:compute.example/logs' },
            { label: 'Valid', url: 'https://compute.example/logs' },
          ],
        }),
      ],
    ]);
    expect(
      await screen.findByRole('link', { name: /Valid.*evaluate.*compute.example/ })
    ).toHaveAttribute('href', 'https://compute.example/logs');
    expect(
      screen.queryByRole('link', { name: /blank\.example|unlabelled\.example|Invalid|Credentials/ })
    ).toBeNull();
  });

  it('keeps links for separate attempts across all step pages', async () => {
    renderJob([
      [
        makeStep('step-1', 'evaluate', 'attempt-1', {
          links: [{ label: 'Provider job', url: PROVIDER_URL }],
        }),
      ],
      [
        makeStep('step-2', 'evaluate', 'attempt-2', {
          links: [{ label: 'Provider job', url: 'https://compute.example/jobs/job-2' }],
        }),
      ],
    ]);
    await screen.findByRole('link', { name: /Provider job.*evaluate/ });
    fireEvent.click(await screen.findByRole('button', { name: 'Load previous attempt links' }));
    await waitFor(() =>
      expect(screen.getAllByRole('link', { name: /Provider job.*evaluate/ })).toHaveLength(2)
    );
    const links = screen.getAllByRole('link', { name: /Provider job.*evaluate/ });
    expect(links).toHaveLength(2);
    expect(links[0]).toHaveAttribute('href', PROVIDER_URL);
    expect(links[1]).toHaveAttribute('href', 'https://compute.example/jobs/job-2');
  });

  it('clears links when the same job name resolves to a new job ID', async () => {
    const queryCache = new QueryCache();
    renderJob(
      [
        [
          makeStep('step-1', 'evaluate', 'attempt-1', {
            links: [{ label: 'Old job logs', url: PROVIDER_URL }],
          }),
        ],
      ],
      'completed',
      queryCache
    );
    expect(await screen.findByRole('link', { name: /Old job logs/ })).toBeInTheDocument();
    const newAttempts = vi.fn(() => HttpResponse.json({ data: [] }));
    server.use(
      http.get(JOB_URL, () =>
        HttpResponse.json({
          id: 'replacement',
          name: JOB_NAME,
          status: 'completed',
          workspace: DEFAULT_WORKSPACE,
        })
      ),
      http.get(
        `${PLATFORM_BASE_URL}/apis/jobs/v2/workspaces/${DEFAULT_WORKSPACE}/jobs/replacement/attempts`,
        newAttempts
      )
    );
    const jobQuery = queryCache.find({
      queryKey: getJobsGetJobQueryKey(DEFAULT_WORKSPACE, JOB_NAME),
    });
    expect(jobQuery).toBeDefined();
    await act(async () => {
      await jobQuery?.fetch();
    });
    await waitFor(() => expect(screen.queryByRole('link', { name: /Old job logs/ })).toBeNull());
    await waitFor(() => expect(newAttempts).toHaveBeenCalled());
    expect(screen.queryByRole('link', { name: /Old job logs/ })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Load previous attempt links' })).toBeNull();
  });

  it('fetches final links even when the first active request is still pending', async () => {
    const cache = new QueryCache();
    renderJob([[]], 'active', cache);
    let finish: () => void = () => {};
    const pending = new Promise<void>((resolve) => {
      finish = resolve;
    });
    const first = vi.fn(async () => {
      await pending;
      return HttpResponse.json({ data: [] });
    });
    server.use(http.get(ATTEMPT_STEPS, first));
    try {
      await waitFor(() => expect(first).toHaveBeenCalled());
      server.use(
        http.get(JOB_URL, () =>
          HttpResponse.json({
            id: JOB_NAME,
            name: JOB_NAME,
            attempt_id: 'attempt-1',
            status: 'completed',
            workspace: DEFAULT_WORKSPACE,
          })
        ),
        http.get(ATTEMPT_STEPS, () =>
          HttpResponse.json({
            data: [
              makeStep('step-1', 'evaluate', 'attempt-1', {
                links: [{ label: 'Final logs', url: PROVIDER_URL }],
              }),
            ],
          })
        )
      );
      await act(async () => {
        await cache.find({ queryKey: getJobsGetJobQueryKey(DEFAULT_WORKSPACE, JOB_NAME) })?.fetch();
      });
      expect(await screen.findByRole('link', { name: /Final logs/ })).toBeInTheDocument();
    } finally {
      finish();
    }
  });

  it('preserves a focused link when the final fetch is pending and then fails', async () => {
    const onError = vi.fn();
    const queryCache = new QueryCache({ onError });
    renderJob(
      [
        [
          makeStep('step-1', 'evaluate', 'attempt-1', {
            links: [{ label: 'Provider job', url: PROVIDER_URL }],
          }),
        ],
      ],
      'active',
      queryCache
    );
    const link = await screen.findByRole('link', { name: /Provider job.*evaluate/ });
    link.focus();

    let finish: () => void = () => {};
    const pending = new Promise<void>((resolve) => {
      finish = resolve;
    });
    const finalFetch = vi.fn(async () => {
      await pending;
      return HttpResponse.error();
    });
    server.use(
      http.get(JOB_URL, () =>
        HttpResponse.json({
          id: JOB_NAME,
          attempt_id: 'attempt-1',
          name: JOB_NAME,
          status: 'completed',
          workspace: DEFAULT_WORKSPACE,
        })
      ),
      http.get(ATTEMPT_STEPS, finalFetch)
    );
    const jobQuery = queryCache.find({
      queryKey: getJobsGetJobQueryKey(DEFAULT_WORKSPACE, JOB_NAME),
    });
    expect(jobQuery).toBeDefined();
    await act(async () => {
      await jobQuery?.fetch();
    });
    await waitFor(() => expect(finalFetch).toHaveBeenCalled());
    expect(link).toHaveFocus();
    finish();
    await waitFor(() => expect(onError).toHaveBeenCalled());
    expect(screen.getByRole('link', { name: /Provider job.*evaluate/ })).toHaveFocus();
    expect(screen.getByRole('status')).toHaveTextContent('may be out of date');
    server.use(http.get(ATTEMPT_STEPS, () => HttpResponse.json({ data: [] })));
    fireEvent.click(screen.getByRole('button', { name: 'Retry links' }));
    await waitFor(() =>
      expect(screen.queryByRole('link', { name: /Provider job.*evaluate/ })).toBeNull()
    );
    expect(screen.queryByRole('button', { name: 'Retry links' })).toBeNull();
  });

  it('keeps focus on an existing link when another step adds a link while polling', async () => {
    const existingStep = makeStep('step-2', 'evaluate', 'attempt-1', {
      links: [{ label: 'Provider job', url: PROVIDER_URL }],
    });
    renderJob([[makeStep('step-1', 'prepare', 'attempt-1'), existingStep]], 'active');
    const existing = await screen.findByRole('link', { name: /Provider job.*evaluate/ });
    existing.focus();
    expect(existing).toHaveFocus();
    server.use(
      http.get(ATTEMPT_STEPS, () =>
        HttpResponse.json({
          data: [
            makeStep('step-1', 'prepare', 'attempt-1', {
              links: [{ label: 'Preparation logs', url: 'https://logs.example/prepare' }],
            }),
            existingStep,
          ],
        })
      )
    );
    await screen.findByRole('link', { name: /Preparation logs.*prepare/ }, { timeout: 7000 });
    expect(screen.getByRole('link', { name: /Provider job.*evaluate/ })).toHaveFocus();
  });

  it('polls only the current attempt until a link appears', async () => {
    let requests = 0;
    let historyRequests = 0;
    renderJob(
      [[makeStep('past', 'prepare', 'previous'), makeStep('step-1', 'evaluate', 'attempt-1')]],
      'active'
    );
    server.use(
      http.get(ATTEMPT_STEPS, ({ params }) => {
        if (params.attempt === 'previous') {
          historyRequests++;
          return HttpResponse.json({ data: [] });
        }
        requests += 1;
        return HttpResponse.json({
          data:
            requests === 1
              ? []
              : [
                  makeStep('step-1', 'evaluate', 'attempt-1', {
                    links: [{ label: 'Provider job', url: PROVIDER_URL }],
                  }),
                ],
        });
      })
    );
    expect(
      await screen.findByRole('link', { name: /Provider job.*evaluate/ }, { timeout: 7000 })
    ).toBeInTheDocument();
    expect(requests).toBeGreaterThanOrEqual(2);
    expect(historyRequests).toBe(0);
  });
});
