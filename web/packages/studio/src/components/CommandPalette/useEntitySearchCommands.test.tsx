// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  ENTITY_SEARCH_DEBOUNCE_MS,
  useEntitySearchCommands,
} from '@studio/components/CommandPalette/useEntitySearchCommands';
import { PLATFORM_BASE_URL } from '@studio/constants/environment';
import { server } from '@studio/mocks/node';
import { PluginContext } from '@studio/plugins/PluginContext';
import {
  getAgentDetailRoute,
  getDatasetDetailRoute,
  getEvaluationResultDetailsRoute,
  getFilesetDetailRoute,
  getWorkspaceBaseModelsRoute,
  getWorkspaceJobDetailRoute,
} from '@studio/routes/utils';
import { TestProviders } from '@studio/tests/util/TestProviders';
import { renderHook, waitFor } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import type { PropsWithChildren } from 'react';

const WS = 'test-workspace';

const page = (data: unknown[]) => ({
  data,
  pagination: {
    page: 1,
    page_size: data.length,
    current_page_size: data.length,
    total_pages: 1,
    total_results: data.length,
  },
});

/** Answers every list the palette searches and records the requests. */
const mockLists = () => {
  const requests: URL[] = [];
  const list = (path: string, data: unknown[]) =>
    http.get(`${PLATFORM_BASE_URL}/apis${path}`, ({ request }) => {
      requests.push(new URL(request.url));
      return HttpResponse.json(page(data));
    });
  server.use(
    list('/models/v2/workspaces/:workspace/models', [{ name: 'llama-3', workspace: WS }]),
    list('/files/v2/workspaces/:workspace/filesets', [
      { name: 'llama-train', workspace: WS, purpose: 'dataset' },
      { name: 'llama-weights', workspace: WS, purpose: 'model' },
    ]),
    list('/evals/v2/workspaces/:workspace/evaluate/jobs', [{ name: 'llama-eval', workspace: WS }]),
    list('/jobs/v2/workspaces/:workspace/jobs', [
      { name: 'llama-finetune', workspace: WS, status: 'completed' },
    ]),
    list('/agents/v2/workspaces/:workspace/agents', [
      { name: 'llama-helper', workspace: WS },
      { name: 'support-bot', workspace: WS },
    ])
  );
  const to = (service: string) =>
    requests.find((url) => url.pathname.includes(`/apis/${service}/`));
  return { requests, to };
};

const WithAgentsPlugin = ({ children }: PropsWithChildren) => (
  <TestProviders>
    <PluginContext.Provider
      value={{ plugins: [], installedNames: new Set(['agents']), isLoaded: true, isError: false }}
    >
      {children}
    </PluginContext.Provider>
  </TestProviders>
);

const search = (query: string, enabled = true, wrapper = WithAgentsPlugin) =>
  renderHook(() => useEntitySearchCommands(WS, query, enabled), { wrapper });

const settle = () => new Promise((resolve) => setTimeout(resolve, ENTITY_SEARCH_DEBOUNCE_MS + 100));

describe('useEntitySearchCommands', () => {
  it('waits for two characters before searching', async () => {
    const { requests } = mockLists();
    const { result } = search('l');

    await settle();

    expect(requests).toHaveLength(0);
    expect(result.current).toEqual({ commands: [], isSearching: false });
  });

  it('does not search while the palette is closed', async () => {
    const { requests } = mockLists();
    const { result } = search('llama', false);

    await settle();

    expect(requests).toHaveLength(0);
    expect(result.current.commands).toEqual([]);
  });

  it('searches each list by name and links every match to its page', async () => {
    const { to } = mockLists();
    const { result } = search('llama');

    await waitFor(() => expect(result.current.commands).toHaveLength(6));

    expect(
      result.current.commands.map(({ group, label, href }) => ({ group, label, href }))
    ).toEqual([
      {
        group: 'Models',
        label: 'llama-3',
        href: getWorkspaceBaseModelsRoute(WS, { model: 'llama-3' }),
      },
      { group: 'Datasets', label: 'llama-train', href: getDatasetDetailRoute(WS, 'llama-train') },
      {
        group: 'Filesets',
        label: 'llama-weights',
        href: getFilesetDetailRoute(WS, 'llama-weights'),
      },
      {
        group: 'Model Evaluations',
        label: 'llama-eval',
        href: getEvaluationResultDetailsRoute(WS, 'llama-eval'),
      },
      {
        group: 'Jobs',
        label: 'llama-finetune',
        href: getWorkspaceJobDetailRoute(WS, 'llama-finetune'),
      },
      { group: 'Agents', label: 'llama-helper', href: getAgentDetailRoute(WS, 'llama-helper') },
    ]);
    for (const service of ['models', 'files', 'jobs']) {
      expect(to(service)?.searchParams.get('filter[name][$like]')).toBe('llama');
    }
    expect(to('evals')?.searchParams.get('filter')).toContain('"$like":"llama"');
    // No name filter exists for agents; they are matched in the browser.
    expect(to('agents')?.searchParams.has('filter[name][$like]')).toBe(false);
  });

  it('skips agents when the agents plugin is not installed', async () => {
    const { requests } = mockLists();
    const { result } = search('llama', true, TestProviders);

    await waitFor(() => expect(result.current.commands).toHaveLength(5));

    expect(requests.some((url) => url.pathname.includes('/apis/agents/'))).toBe(false);
  });

  it('reports a search in progress until the results arrive', async () => {
    mockLists();
    const { result } = search('llama');

    expect(result.current.isSearching).toBe(true);
    await waitFor(() => expect(result.current.isSearching).toBe(false));
    expect(result.current.commands).not.toHaveLength(0);
  });
});
