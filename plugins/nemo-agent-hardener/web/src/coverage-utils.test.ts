// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it, vi } from 'vitest';

const { mutationConfigs, queryConfigs, customFetchMock, platform, hostSdk } = vi.hoisted(() => {
  const mutationConfigs: Array<Record<string, unknown>> = [];
  const queryConfigs: Array<Record<string, unknown>> = [];
  const customFetchMock = vi.fn(async () => ({ ok: true }));
  const platform = {
    filesCreateFileset: vi.fn(async (workspace: string, body: { name: string }) => ({ workspace, name: body.name })),
    filesUploadFile: vi.fn(async () => ({})),
  };
  const hostSdk = {
    agents: {
      agentsListAgents: vi.fn(async (_workspace: string, params: { page: number }) => ({
        data: params.page === 1 ? [{ name: 'a' }] : [{ name: 'b' }],
        pagination: { total_pages: 2 },
      })),
    },
  };
  return { mutationConfigs, queryConfigs, customFetchMock, platform, hostSdk };
});

vi.mock('@tanstack/react-query', () => ({
  useMutation: vi.fn((config: Record<string, unknown>) => {
    mutationConfigs.push(config);
    return { mutate: vi.fn(), mutateAsync: vi.fn() };
  }),
  useQuery: vi.fn((config: Record<string, unknown>) => {
    queryConfigs.push(config);
    return { data: undefined };
  }),
}));

vi.mock('@agent-hardener/api/fetcher', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./api/fetcher')>();
  return { ...actual, customFetch: customFetchMock };
});
vi.mock('@agent-hardener/api/platform', () => ({ useHelixSdk: () => platform }));
vi.mock('@agent-hardener/host', () => ({ useHost: () => ({ sdk: hostSdk }) }));
vi.mock('axios', () => ({ default: vi.fn(async () => ({ data: { ok: true } })) }));

import axios from 'axios';
import { authHeader, apiUrl, configureClient, customFetch } from './api/fetcher';
import { useAgentsForSelect } from './api/agents';
import {
  useInspectAgent,
  useInspectProject,
  useUploadBenignSuiteFileset,
  useUploadHitlogFileset,
  useUploadProjectFileset,
} from './api/filesets';
import { EVENT_TYPES, categoryOf } from './components/eventTypes';
import { pendingInterview, pendingReview } from './components/hitlTypes';
import { parseEnvPairs, splitList } from './formValues';
import {
  ROUTE_PATHS,
  getAgentHardenerManifestDetailRoute,
  getAgentHardenerManifestListRoute,
  getAgentHardenerRunDetailsRoute,
  getAgentHardenerRunListRoute,
  getNewAgentHardenerManifestRoute,
  getSecretsRoute,
} from './paths';

describe('agent-hardener web helpers', () => {
  it('builds all plugin routes', () => {
    expect(ROUTE_PATHS.manifestNew).toBe('manifests/new');
    expect(getAgentHardenerRunListRoute('ws')).toContain('/workspaces/ws/plugin/agent-hardener');
    expect(getAgentHardenerRunDetailsRoute('ws', 'a/b')).toContain('a%2Fb');
    expect(getAgentHardenerManifestListRoute('ws')).toContain('/manifests');
    expect(getNewAgentHardenerManifestRoute('ws')).toContain('/manifests/new');
    expect(getAgentHardenerManifestDetailRoute('ws', 'm/n')).toContain('m%2Fn');
    expect(getSecretsRoute('ws')).toBe('/workspaces/ws/secrets');
  });

  it('parses form list and env values', () => {
    expect(splitList(' a, ,b ')).toEqual(['a', 'b']);
    expect(splitList(undefined)).toEqual([]);
    expect(parseEnvPairs('A=1, B=x=y, BAD')).toEqual({ A: '1', B: 'x=y' });
    expect(parseEnvPairs(undefined)).toEqual({});
  });

  it('reads pending HITL prompts', () => {
    const interview = { round: 2, questions: [] };
    expect(pendingInterview({ interview })).toBe(interview);
    expect(pendingInterview({ interview, interview_response: { round: 2 } })).toBeNull();
    expect(pendingInterview({ interview: { round: 'x' } })).toBeNull();
    expect(pendingInterview(undefined)).toBeNull();
    const review = { round: 1, suite: [] };
    expect(pendingReview({ review })).toBe(review);
    expect(pendingReview({ review, review_response: { round: 1 } })).toBeNull();
    expect(pendingReview({ review: { round: 'x' } })).toBeNull();
    expect(pendingReview(undefined)).toBeNull();
  });

  it('categorizes every event and ignores unknown events', () => {
    for (const event of EVENT_TYPES) expect(categoryOf(event)).toBeTruthy();
    expect(categoryOf('unknown')).toBeUndefined();
  });

  it('configures and invokes the fetcher', async () => {
    configureClient({ baseUrl: 'http://host', getAccessToken: () => 'token' });
    expect(apiUrl('/x')).toBe('http://host/x');
    expect(authHeader()).toEqual({ Authorization: 'Bearer token' });
    vi.mocked(axios).mockResolvedValueOnce({ data: { ok: true } } as never);
    await expect(customFetch({ url: '/x', method: 'GET' })).resolves.toEqual({ ok: true });
    configureClient({ baseUrl: '', getAccessToken: () => '' });
    expect(authHeader()).toEqual({});
  });

  it('paginates the agent picker', async () => {
    useAgentsForSelect('ws');
    const queryFn = queryConfigs.at(-1)?.queryFn as (ctx: { signal: AbortSignal }) => Promise<unknown>;
    await expect(queryFn({ signal: new AbortController().signal })).resolves.toEqual([{ name: 'a' }, { name: 'b' }]);
  });

  it('uploads hitlogs, suites, projects, and inspects project/agent', async () => {
    customFetchMock.mockClear();
    const file = new File(['abc'], 'a.txt', { type: 'text/plain' });
    useUploadHitlogFileset();
    useUploadBenignSuiteFileset();
    useUploadProjectFileset();
    useInspectProject();
    useInspectAgent();

    const fns = mutationConfigs.map((config) => config.mutationFn as (input: unknown) => Promise<unknown>);
    await fns[0]({ workspace: 'ws', manifestName: 'm', file });
    await fns[1]({ workspace: 'ws', manifestName: 'm', file });
    await fns[2]({ workspace: 'ws', manifestName: 'm', file });
    await fns[3]({ workspace: 'ws', projectFileset: 'ws/f', dockerfile: 'Dockerfile' });
    await fns[4]({ workspace: 'ws', agent: 'ws/a' });
    expect(platform.filesCreateFileset).toHaveBeenCalledTimes(3);
    expect(customFetchMock).toHaveBeenCalledTimes(2);
  });
});
