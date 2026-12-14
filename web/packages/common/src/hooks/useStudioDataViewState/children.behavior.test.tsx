// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Runs the REAL StudioDataView (no DataView mocks) against a fake paginated API with the
 * `useStudioDataViewState`. Answers:
 *   1. Do DataView children keep working when state comes from the URL?
 *   2. Does an action unmount/remount DataView (toolbar probe) or its cells beyond what changed?
 *   3. How many requests does one action cause (a double fetch is a visible reload)?
 *   4. Does the table flash an extra 'loading' status?
 */
import * as DataView from '@nemo/common/src/components/DataView/internal';
import { StudioDataView } from '@nemo/common/src/components/DataView/StudioDataView';
import { useStudioDataViewState } from '@nemo/common/src/hooks/useStudioDataViewState/index';
import {
  keepPreviousData,
  QueryClient,
  QueryClientProvider,
  useQuery,
} from '@tanstack/react-query';
import { act, render, screen, waitFor } from '@testing-library/react';
import { useEffect } from 'react';
import { MemoryRouter, useNavigate } from 'react-router';

vi.mock('use-debounce', () => ({ useDebounce: (value: unknown) => [value] }));

interface Row {
  id: string;
  name: string;
  score: number;
}
const ROWS: Row[] = Array.from({ length: 120 }, (_, i) => ({
  id: `r${i}`,
  name: `name-${i}`,
  score: i,
}));

interface Query {
  pageIndex: number;
  pageSize: number;
  sort: string;
  search: string;
  minScore: number | undefined;
}
let fetchCalls: Query[] = [];
const fakeApi = async (q: Query) => {
  fetchCalls.push(q);
  let rows = ROWS.filter((r) => r.name.includes(q.search) && r.score >= (q.minScore ?? 0));
  if (q.sort) {
    const desc = q.sort.startsWith('-');
    const key = q.sort.replace(/^-/, '') as keyof Row;
    rows = [...rows].sort((a, b) => (a[key] > b[key] ? 1 : -1) * (desc ? -1 : 1));
  }
  const start = q.pageIndex * q.pageSize;
  return { rows: rows.slice(start, start + q.pageSize), total: rows.length };
};

const counts = { probeMount: 0, probeUnmount: 0, cellMount: 0, cellUnmount: 0 };
let statuses: (string | undefined)[] = [];

const Probe = () => {
  useEffect(() => {
    counts.probeMount += 1;
    return () => {
      counts.probeUnmount += 1;
    };
  }, []);
  return <span data-testid="probe" />;
};
const Cell = ({ value }: { value: string }) => {
  useEffect(() => {
    counts.cellMount += 1;
    return () => {
      counts.cellUnmount += 1;
    };
  }, []);
  return <span>{value}</span>;
};

let state: DataView.DataViewState;
let navigate: ReturnType<typeof useNavigate>;

const Harness = ({ useState }: { useState: () => DataView.DataViewState }) => {
  state = useState();
  navigate = useNavigate();
  const minScore = (
    state.columnFiltering.state.find((f) => f.id === 'score')?.value as
      | { $gte?: number }
      | undefined
  )?.$gte;
  const { pageIndex, pageSize } = state.pagination.state;
  const s = state.sorting.state[0];
  const { data, isLoading, isPlaceholderData } = useQuery({
    queryKey: [pageIndex, pageSize, s?.id, s?.desc, state.searchBar.state, minScore],
    queryFn: () =>
      fakeApi({
        pageIndex,
        pageSize,
        sort: s ? `${s.desc ? '-' : ''}${s.id}` : '',
        search: state.searchBar.state,
        minScore,
      }),
    placeholderData: keepPreviousData,
  });
  const status = isLoading || isPlaceholderData ? 'loading' : undefined;
  statuses.push(status);

  return (
    <StudioDataView<Row>
      dataViewState={state}
      searchField="name"
      toolbarSlotStart={<Probe />}
      makeColumns={(helper) => [
        helper.accessor('name', {
          id: 'name',
          header: 'Name',
          cell: (ctx) => <Cell value={ctx.getValue()} />,
        }),
        helper.accessor('score', { id: 'score', header: 'Score' }),
      ]}
      attributes={{
        DataViewRoot: {
          data: data?.rows ?? [],
          totalCount: data?.total ?? 0,
          requestStatus: status,
        },
      }}
    />
  );
};

const mount = (useState: () => DataView.DataViewState, entry = '/') =>
  render(
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      <MemoryRouter initialEntries={[entry]}>
        <Harness useState={useState} />
      </MemoryRouter>
    </QueryClientProvider>
  );

/** Runs `action`, waits for the request it triggers, returns what it cost. */
const measure = async (action: () => void) => {
  const before = { ...counts, fetches: fetchCalls.length, renders: statuses.length };
  act(action);
  await waitFor(() => expect(fetchCalls.length).toBeGreaterThan(before.fetches));
  await act(async () => {}); // flush the response + any follow-up Effect writes
  await waitFor(() => expect(statuses.at(-1)).toBeUndefined());
  return {
    fetches: fetchCalls.length - before.fetches,
    renders: statuses.length - before.renders,
    loadingRenders: statuses.slice(before.renders).filter((x) => x === 'loading').length,
    probeUnmounts: counts.probeUnmount - before.probeUnmount,
    cellMounts: counts.cellMount - before.cellMount,
    cellUnmounts: counts.cellUnmount - before.cellUnmount,
    last: fetchCalls.at(-1)!,
  };
};

const label = 'URL-owned hook';
const useState = useStudioDataViewState;

describe('real DataView + URL-owned useStudioDataViewState', () => {
  beforeEach(() => {
    fetchCalls = [];
    statuses = [];
    Object.assign(counts, { probeMount: 0, probeUnmount: 0, cellMount: 0, cellUnmount: 0 });
  });
  const report = (name: string, m: Awaited<ReturnType<typeof measure>>) => {
    const { last: _last, ...rest } = m;
    console.info(`[behavior] ${label} / ${name}: ${JSON.stringify(rest)}`);
  };

  it('renders rows from the first page', async () => {
    mount(useState);
    expect(await screen.findByText('name-0')).toBeInTheDocument();
    expect(fetchCalls).toHaveLength(1);
    expect(counts.probeMount).toBe(1);
  });

  it('page change: one request, DataView stays mounted', async () => {
    mount(useState, '/?page=1&page_size=25');
    await screen.findByText('name-0');
    const m = await measure(() => state.pagination.set((p) => ({ ...p, pageIndex: 2 })));
    report('page change', m);
    expect(m.last).toMatchObject({ pageIndex: 2, pageSize: 25 });
    expect(m.fetches).toBe(1);
    expect(m.probeUnmounts).toBe(0);
    expect(await screen.findByText('name-50')).toBeInTheDocument();
  });

  it('sort on page 3: resets to page 1 with one request', async () => {
    mount(useState, '/?page=3&page_size=25');
    await screen.findByText('name-50');
    const m = await measure(() => state.sorting.set([{ id: 'score', desc: true }]));
    report('sort on page 3', m);
    expect(m.last).toMatchObject({ pageIndex: 0, sort: '-score' });
    expect(m.fetches).toBe(1);
    expect(m.probeUnmounts).toBe(0);
    expect(await screen.findByText('name-119')).toBeInTheDocument();
  });

  it('search on page 3: resets to page 1 with one request', async () => {
    mount(useState, '/?page=3&page_size=25');
    await screen.findByText('name-50');
    const m = await measure(() => state.searchBar.set('name-7'));
    report('search on page 3', m);
    expect(m.last).toMatchObject({ pageIndex: 0, search: 'name-7' });
    expect(m.fetches).toBe(1);
    expect(m.probeUnmounts).toBe(0);
  });

  it('column filter on page 3 (goToFirstPage then set, as useCustomReactTable does)', async () => {
    mount(useState, '/?page=3&page_size=25');
    await screen.findByText('name-50');
    const m = await measure(() => {
      state.pagination.goToFirstPage();
      state.columnFiltering.set([{ id: 'score', value: { $gte: 100 } }]);
    });
    report('column filter on page 3', m);
    expect(m.last).toMatchObject({ pageIndex: 0, minScore: 100 });
    expect(m.fetches).toBe(1);
    expect(m.probeUnmounts).toBe(0);
  });

  it('external URL change (back/forward): one request', async () => {
    mount(useState, '/?page=1&page_size=25');
    await screen.findByText('name-0');
    const m = await measure(() => navigate('/?page=4&page_size=25&sort=-score'));
    report('external URL change', m);
    expect(m.last).toMatchObject({ pageIndex: 3, sort: '-score' });
    expect(m.fetches).toBe(1);
    expect(m.probeUnmounts).toBe(0);
  });

  it('deep link restores every slice on first render', async () => {
    const filters = encodeURIComponent(JSON.stringify([{ id: 'score', value: { $gte: 10 } }]));
    mount(useState, `/?page=2&page_size=25&sort=-score&s=name-&filters=${filters}`);
    await screen.findByText('name-94'); // page 2 of score-desc starts at score 94
    expect(fetchCalls[0]).toMatchObject({
      pageIndex: 1,
      sort: '-score',
      search: 'name-',
      minScore: 10,
    });
    expect(fetchCalls).toHaveLength(1);
  });
});
