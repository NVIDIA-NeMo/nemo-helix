// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { DEFAULT_WORKSPACE } from '@nemo/common/src/models/constants';
import type { Span } from '@nemo/sdk/generated/platform/schema';
import { SpanKind } from '@nemo/sdk/generated/platform/schema/SpanKind';
import { SpanStatus } from '@nemo/sdk/generated/platform/schema/SpanStatus';
import { getGetSpanQueryKey } from '@nemo/sdk/generated/platform/spans';
import { mockApiUrl } from '@studio/mocks/mockApiUrl';
import { server } from '@studio/mocks/node';
import { TestCaseTabs } from '@studio/routes/EvaluationSessionDetailRoute/TestCaseTabs';
import { render, screen, waitFor } from '@studio/tests/util/render';
import { buildSpanTree, type SessionTrajectory } from '@studio/util/intakeTelemetry';
import { QueryCache } from '@tanstack/react-query';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { useState } from 'react';

const span = (overrides: Partial<Span> & Pick<Span, 'span_id' | 'kind'>): Span => ({
  session_id: 'session',
  workspace: 'default',
  source: 'test',
  trace_id: 'trace',
  started_at: '2026-10-16T00:00:00Z',
  ingested_at: '2026-10-16T00:00:00Z',
  status: SpanStatus.success,
  ...overrides,
});

const trajectoryOf = (spans: Span[]): SessionTrajectory[] => [
  {
    trace: {
      id: 'trace',
      session_id: 'session',
      workspace: 'default',
      started_at: '2026-10-16T00:00:00Z',
      status: SpanStatus.success,
    },
    spans,
    spanTree: buildSpanTree(spans),
  },
];

const mockReply = (output: string | undefined) =>
  server.use(
    http.get(mockApiUrl(getGetSpanQueryKey, ':workspace', ':spanId'), ({ params }) =>
      HttpResponse.json(span({ span_id: String(params['spanId']), kind: SpanKind.AGENT, output }))
    )
  );

describe('TestCaseTabs', () => {
  it.each([null, '', ' \n '])(
    'finds the root reply after a completed invocation returns %j',
    async (output) => {
      const root = span({
        span_id: 'root',
        kind: SpanKind.AGENT,
        ended_at: '2026-10-16T00:01:00Z',
      });
      const invocation = span({
        span_id: 'invocation',
        kind: SpanKind.AGENT,
        parent_span_id: 'root',
        ended_at: '2026-10-16T00:01:00Z',
      });
      server.use(
        http.get(mockApiUrl(getGetSpanQueryKey, ':workspace', ':spanId'), ({ params }) =>
          HttpResponse.json(
            params['spanId'] === 'invocation'
              ? { ...invocation, output }
              : { ...root, output: 'The final answer.' }
          )
        )
      );

      render(
        <TestCaseTabs
          workspace="default"
          trajectories={trajectoryOf([root, invocation])}
          traceView={null}
        />
      );

      expect(await screen.findByText('The final answer.')).toBeInTheDocument();
      expect(screen.queryByText('No reply was recorded for this test.')).not.toBeInTheDocument();
    }
  );

  it('keeps loading visible while an ancestor reply is pending', async () => {
    const root = span({ span_id: 'root', kind: SpanKind.AGENT, ended_at: '2026-10-16T00:01:00Z' });
    const child = span({
      span_id: 'child',
      kind: SpanKind.AGENT,
      parent_span_id: 'root',
      ended_at: root.ended_at,
    });
    let rootRequested = false;
    let finishRoot: (() => void) | undefined;
    const rootReady = new Promise<void>((resolve) => {
      finishRoot = resolve;
    });
    server.use(
      http.get(mockApiUrl(getGetSpanQueryKey, ':workspace', ':spanId'), async ({ params }) => {
        if (params['spanId'] === 'child') {
          return HttpResponse.json(child);
        }
        rootRequested = true;
        await rootReady;
        return HttpResponse.json({ ...root, output: 'Ancestor answer.' });
      })
    );
    render(
      <TestCaseTabs
        workspace="default"
        trajectories={trajectoryOf([root, child])}
        traceView={null}
      />
    );
    try {
      await waitFor(() => expect(rootRequested).toBe(true));
      expect(screen.getByLabelText('Rendering payload')).toBeInTheDocument();
      expect(screen.queryByText('No reply was recorded for this test.')).not.toBeInTheDocument();
    } finally {
      finishRoot?.();
    }
    expect(await screen.findByText('Ancestor answer.')).toBeInTheDocument();
  });

  it('prefers a populated inner reply over its wrapper', async () => {
    const root = span({ span_id: 'root', kind: SpanKind.AGENT, ended_at: '2026-10-16T00:01:00Z' });
    const invocation = span({
      span_id: 'invocation',
      kind: SpanKind.AGENT,
      parent_span_id: 'root',
      ended_at: root.ended_at,
    });
    server.use(
      http.get(mockApiUrl(getGetSpanQueryKey, ':workspace', ':spanId'), ({ params }) =>
        HttpResponse.json(
          params['spanId'] === 'invocation'
            ? { ...invocation, output: 'The inner answer.' }
            : { ...root, output: 'Handing off.' }
        )
      )
    );

    render(
      <TestCaseTabs
        workspace="default"
        trajectories={trajectoryOf([root, invocation])}
        traceView={null}
      />
    );

    expect(await screen.findByText('The inner answer.')).toBeInTheDocument();
    expect(screen.queryByText('Handing off.')).not.toBeInTheDocument();
  });

  it('walks empty agent ancestors past model spans to the nearest reply', async () => {
    const root = span({ span_id: 'root', kind: SpanKind.CHAIN });
    const parent = span({
      span_id: 'parent',
      kind: SpanKind.AGENT,
      parent_span_id: 'root',
      ended_at: '2026-10-16T00:01:00Z',
    });
    const model = span({ span_id: 'model', kind: SpanKind.LLM, parent_span_id: 'parent' });
    const child = span({
      span_id: 'child',
      kind: SpanKind.AGENT,
      parent_span_id: 'model',
      ended_at: parent.ended_at,
    });
    const leaf = span({
      span_id: 'leaf',
      kind: SpanKind.AGENT,
      parent_span_id: 'child',
      ended_at: parent.ended_at,
    });
    const summaries = [root, parent, model, child, leaf];
    server.use(
      http.get(mockApiUrl(getGetSpanQueryKey, ':workspace', ':spanId'), ({ params }) =>
        HttpResponse.json({
          ...summaries.find((summary) => summary.span_id === params['spanId']),
          output:
            params['spanId'] === 'parent'
              ? 'Nearest ancestor answer.'
              : params['spanId'] === 'model'
                ? 'Raw model output.'
                : undefined,
        })
      )
    );

    render(
      <TestCaseTabs workspace="default" trajectories={trajectoryOf(summaries)} traceView={null} />
    );

    expect(await screen.findByText('Nearest ancestor answer.')).toBeInTheDocument();
    expect(screen.queryByText('Raw model output.')).not.toBeInTheDocument();
  });

  it('shows the empty state when every reply candidate is empty', async () => {
    mockReply(undefined);
    render(
      <TestCaseTabs
        workspace="default"
        trajectories={trajectoryOf([
          span({ span_id: 'root', kind: SpanKind.AGENT, ended_at: '2026-10-16T00:01:00Z' }),
          span({
            span_id: 'child',
            kind: SpanKind.AGENT,
            parent_span_id: 'root',
            ended_at: '2026-10-16T00:01:00Z',
          }),
        ])}
        traceView={null}
      />
    );
    expect(await screen.findByText('No reply was recorded for this test.')).toBeInTheDocument();
  });

  it.each(['request failure', 'wrong session', 'wrong trace', 'wrong span'])(
    'does not hide %s with a parent reply',
    async (failure) => {
      const root = span({
        span_id: 'root',
        kind: SpanKind.AGENT,
        ended_at: '2026-10-16T00:01:00Z',
      });
      const child = span({
        span_id: 'child',
        kind: SpanKind.AGENT,
        parent_span_id: 'root',
        ended_at: root.ended_at,
      });
      server.use(
        http.get(mockApiUrl(getGetSpanQueryKey, ':workspace', ':spanId'), ({ params }) => {
          if (params['spanId'] === 'root') {
            return HttpResponse.json({ ...root, output: 'Parent answer.' });
          }
          return failure === 'request failure'
            ? HttpResponse.json({ detail: 'Span store unavailable' }, { status: 500 })
            : HttpResponse.json({
                ...child,
                session_id: failure === 'wrong session' ? 'another-session' : child.session_id,
                trace_id: failure === 'wrong trace' ? 'another-trace' : child.trace_id,
                span_id: failure === 'wrong span' ? 'another-span' : child.span_id,
              });
        })
      );

      render(
        <TestCaseTabs
          workspace="default"
          trajectories={trajectoryOf([root, child])}
          traceView={null}
        />
      );

      expect(await screen.findByText(/The reply couldn't be loaded/)).toBeInTheDocument();
      expect(screen.queryByText('Parent answer.')).not.toBeInTheDocument();
      expect(screen.queryByText('No reply was recorded for this test.')).not.toBeInTheDocument();
    }
  );

  it('uses the root reply when the inner invocation has no end timestamp', async () => {
    const root = span({ span_id: 'root', kind: SpanKind.AGENT, ended_at: '2026-10-16T00:01:00Z' });
    const child = span({ span_id: 'child', kind: SpanKind.AGENT, parent_span_id: 'root' });
    mockReply('Root answer.');
    render(
      <TestCaseTabs
        workspace="default"
        trajectories={trajectoryOf([root, child])}
        traceView={null}
      />
    );
    expect(await screen.findByText('Root answer.')).toBeInTheDocument();
  });

  it('keeps fallback replies with reused span IDs scoped to their session while navigating', async () => {
    const requests: string[] = [];
    server.use(
      http.get(mockApiUrl(getGetSpanQueryKey, ':workspace', ':spanId'), ({ request, params }) => {
        const sessionId = new URL(request.url).searchParams.get('session_id');
        requests.push(sessionId ?? 'unscoped');
        return sessionId
          ? HttpResponse.json(
              span({
                span_id: String(params['spanId']),
                kind: SpanKind.AGENT,
                session_id: sessionId,
                output:
                  params['spanId'] === 'shared-agent-span' ? `Reply from ${sessionId}` : undefined,
              })
            )
          : new HttpResponse(null, { status: 409 });
      })
    );
    const SessionReplies = () => {
      const [sessionId, setSessionId] = useState('session-a');
      return (
        <>
          <button
            onClick={() =>
              setSessionId((previous) => (previous === 'session-a' ? 'session-b' : 'session-a'))
            }
          >
            Switch session
          </button>
          <TestCaseTabs
            workspace={DEFAULT_WORKSPACE}
            trajectories={trajectoryOf([
              span({
                span_id: 'shared-agent-span',
                kind: SpanKind.AGENT,
                session_id: sessionId,
                ended_at: '2026-10-16T00:01:00Z',
              }),
              span({
                span_id: 'shared-invocation-span',
                kind: SpanKind.AGENT,
                parent_span_id: 'shared-agent-span',
                session_id: sessionId,
                ended_at: '2026-10-16T00:01:00Z',
              }),
            ])}
            traceView={null}
          />
        </>
      );
    };
    const user = userEvent.setup();
    render(<SessionReplies />, {
      queryClientConfig: { defaultOptions: { queries: { retry: false, staleTime: Infinity } } },
    });

    expect(await screen.findByText('Reply from session-a')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Switch session' }));
    expect(await screen.findByText('Reply from session-b')).toBeInTheDocument();
    expect(screen.queryByText('Reply from session-a')).not.toBeInTheDocument();
    const completedRequests = requests.length;
    await user.click(screen.getByRole('button', { name: 'Switch session' }));
    expect(await screen.findByText('Reply from session-a')).toBeInTheDocument();
    expect(new Set(requests)).toEqual(new Set(['session-a', 'session-b']));
    expect(requests).toHaveLength(completedRequests);
  });

  it('shows the agent reply and each tool it called', async () => {
    mockReply('The plan is 61% above demand.');
    const spans = [
      span({ span_id: 'agent', kind: SpanKind.AGENT }),
      span({
        span_id: 'tool-1',
        kind: SpanKind.TOOL,
        parent_span_id: 'agent',
        tool_name: 'get_demand',
      }),
      span({
        span_id: 'tool-2',
        kind: SpanKind.TOOL,
        parent_span_id: 'agent',
        name: 'score_schedule',
      }),
    ];

    const user = userEvent.setup();
    render(
      <TestCaseTabs
        workspace="default"
        trajectories={trajectoryOf(spans)}
        traceView={<div>Span tree</div>}
      />
    );

    expect(await screen.findByText('The plan is 61% above demand.')).toBeInTheDocument();
    await user.click(screen.getByRole('tab', { name: 'Trace' }));
    expect(await screen.findByText('Tool calls (2)')).toBeInTheDocument();
    expect(screen.getByText('Span tree')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /score_schedule/ })).toBeInTheDocument();

    const getDemand = screen.getByRole('button', { name: /get_demand/ });
    await user.click(getDemand);
    expect(getDemand).toHaveClass('nv-button--kind-primary');
  });

  it('says when no reply or tool calls were recorded', async () => {
    mockReply(undefined);
    const user = userEvent.setup();

    render(
      <TestCaseTabs
        workspace="default"
        trajectories={trajectoryOf([span({ span_id: 'wrapper', kind: SpanKind.CHAIN })])}
        traceView={null}
      />
    );

    expect(await screen.findByText('No reply was recorded for this test.')).toBeInTheDocument();
    await user.click(screen.getByRole('tab', { name: 'Trace' }));
    expect(
      await screen.findByText('No tool calls were recorded for this test.')
    ).toBeInTheDocument();
  });

  it('keeps the recorded reply visible after a background refresh fails', async () => {
    const onError = vi.fn();
    const queryCache = new QueryCache({ onError });
    const user = userEvent.setup();
    mockReply('Recorded answer.');
    render(
      <TestCaseTabs
        workspace="default"
        trajectories={trajectoryOf([span({ span_id: 'agent', kind: SpanKind.AGENT })])}
        traceView={null}
      />,
      {
        queryClientConfig: {
          queryCache,
          defaultOptions: { queries: { retry: false, staleTime: 0 } },
        },
      }
    );
    expect(await screen.findByText('Recorded answer.')).toBeInTheDocument();
    await user.click(screen.getByRole('tab', { name: 'Trace' }));
    server.use(
      http.get(mockApiUrl(getGetSpanQueryKey, ':workspace', ':spanId'), () =>
        HttpResponse.json({ detail: 'Span store unavailable' }, { status: 500 })
      )
    );
    await user.click(screen.getByRole('tab', { name: 'Agent reply' }));
    await waitFor(() => expect(onError).toHaveBeenCalled());
    expect(screen.getByText('Recorded answer.')).toBeInTheDocument();
    expect(screen.queryByText(/The reply couldn't be loaded/)).not.toBeInTheDocument();
  });

  it('reports a failed reply fetch instead of a missing reply', async () => {
    server.use(
      http.get(mockApiUrl(getGetSpanQueryKey, ':workspace', ':spanId'), () =>
        HttpResponse.json({ detail: 'Span store unavailable' }, { status: 500 })
      )
    );

    render(
      <TestCaseTabs
        workspace="default"
        trajectories={trajectoryOf([span({ span_id: 'agent', kind: SpanKind.AGENT })])}
        traceView={null}
      />
    );

    expect(await screen.findByText(/The reply couldn't be loaded/)).toBeInTheDocument();
    expect(screen.queryByText('No reply was recorded for this test.')).not.toBeInTheDocument();
  });
});
