// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  decodeColumnFiltersParam,
  encodeColumnFiltersParam,
} from '@nemo/common/src/hooks/useStudioDataViewState/columnFiltersParam';
import {
  useStudioDataViewState,
  type UseStudioDataViewStateOptions,
} from '@nemo/common/src/hooks/useStudioDataViewState/index';
import { act, renderHook } from '@testing-library/react';
import { MemoryRouter, useSearchParams, type SetURLSearchParams } from 'react-router';

// Real DataView.useDataViewState and a real MemoryRouter: the URL is the source of truth.
let urlParams: URLSearchParams;
let setUrlParams: SetURLSearchParams;

const UrlCapture = ({ children }: { children: React.ReactNode }) => {
  [urlParams, setUrlParams] = useSearchParams();
  return <>{children}</>;
};

const setup = (query: Record<string, string> = {}, options?: UseStudioDataViewStateOptions) =>
  renderHook(() => useStudioDataViewState(options), {
    wrapper: ({ children }) => (
      <MemoryRouter initialEntries={[`/?${new URLSearchParams(query)}`]}>
        <UrlCapture>{children}</UrlCapture>
      </MemoryRouter>
    ),
  });

const filtersParam = (filters: Array<{ id: string; value: unknown }>) => ({
  filters: encodeColumnFiltersParam(filters),
});

describe('useStudioDataViewState (URL-owned)', () => {
  it('parses pagination from the URL, falling back to defaults for missing or invalid values', () => {
    const { result } = setup();
    expect(result.current.pagination.state).toEqual({ pageIndex: 0, pageSize: 50 });
    expect(result.current.pagination.isPageIndexDirty).toBe(false);
    expect(result.current.pagination.isPageSizeDirty).toBe(false);

    const { result: custom } = setup({}, { defaultPage: 2, defaultPageSize: 25 });
    expect(custom.current.pagination.state).toEqual({ pageIndex: 1, pageSize: 25 });
    expect(custom.current.pagination.isPageIndexDirty).toBe(false);

    const { result: fromUrl } = setup(
      { page: '5', page_size: '100' },
      { defaultPage: 2, defaultPageSize: 25 }
    );
    expect(fromUrl.current.pagination.state).toEqual({ pageIndex: 4, pageSize: 100 });
    expect(fromUrl.current.pagination.isPageIndexDirty).toBe(true);
    expect(fromUrl.current.pagination.isPageSizeDirty).toBe(true);

    for (const page of ['invalid', '-5', '0']) {
      expect(setup({ page, page_size: page }).result.current.pagination.state).toEqual({
        pageIndex: 0,
        pageSize: 50,
      });
    }
    expect(setup({ page: '999999' }).result.current.pagination.state.pageIndex).toBe(999998);
  });

  it('parses sorting from the URL, with single-sort truncation, multiSort and defaultSort', () => {
    expect(setup().result.current.sorting.state).toEqual([]);
    expect(setup({ sort: '-created_at' }).result.current.sorting.state).toEqual([
      { id: 'created_at', desc: true },
    ]);
    expect(setup({ sort: 'name' }).result.current.sorting.state).toEqual([
      { id: 'name', desc: false },
    ]);

    // A multi-field URL is cut to its first field in single-sort mode, not parsed as one bad id.
    expect(setup({ sort: '-cost_usd.mean,name' }).result.current.sorting.state).toEqual([
      { id: 'cost_usd.mean', desc: true },
    ]);
    expect(
      setup({ sort: '-cost_usd.mean,name' }, { multiSort: true }).result.current.sorting.state
    ).toEqual([
      { id: 'cost_usd.mean', desc: true },
      { id: 'name', desc: false },
    ]);

    const defaultSort = [{ id: 'updated_at', desc: true }];
    expect(setup({}, { defaultSort }).result.current.sorting.state).toEqual(defaultSort);
    expect(setup({ sort: 'name' }, { defaultSort }).result.current.sorting.state).toEqual([
      { id: 'name', desc: false },
    ]);
  });

  it('writes pagination to the URL, drops default values, and keeps unrelated params', () => {
    const { result } = setup({ keep: 'me', sort: '-created_at' });

    act(() => result.current.pagination.set({ pageIndex: 2, pageSize: 100 }));
    expect(result.current.pagination.state).toEqual({ pageIndex: 2, pageSize: 100 });
    expect(urlParams.get('page')).toBe('3');
    expect(urlParams.get('page_size')).toBe('100');
    expect(urlParams.get('keep')).toBe('me');
    expect(urlParams.get('sort')).toBe('-created_at');

    act(() => result.current.pagination.set((p) => ({ ...p, pageIndex: p.pageIndex + 1 })));
    expect(urlParams.get('page')).toBe('4');
    expect(urlParams.get('page_size')).toBe('100');

    act(() => result.current.pagination.set({ pageIndex: 0, pageSize: 50 }));
    expect(urlParams.has('page')).toBe(false);
    expect(urlParams.has('page_size')).toBe(false);
    expect(urlParams.get('keep')).toBe('me');

    act(() => result.current.pagination.set({ pageIndex: 3, pageSize: 50 }));
    act(() => result.current.pagination.goToFirstPage());
    expect(urlParams.has('page')).toBe(false);
  });

  it('follows external URL changes such as browser back/forward', () => {
    const { result } = setup({ page: '3' });
    expect(result.current.pagination.state.pageIndex).toBe(2);

    act(() =>
      setUrlParams({
        page: '5',
        sort: '-name',
        s: 'llama',
        ...filtersParam([{ id: 'type', value: 's3' }]),
      })
    );

    expect(result.current.pagination.state.pageIndex).toBe(4);
    expect(result.current.sorting.state).toEqual([{ id: 'name', desc: true }]);
    expect(result.current.searchBar.state).toBe('llama');
    expect(result.current.columnFiltering.state).toEqual([{ id: 'type', value: 's3' }]);
  });

  it('sorting writes the URL, resets the page, and omits a sort equal to defaultSort', () => {
    const defaultSort = [{ id: 'created_at', desc: true }];
    const { result } = setup({ page: '5', keep: 'me' }, { defaultSort });

    act(() => result.current.sorting.set([{ id: 'name', desc: false }]));
    expect(urlParams.get('sort')).toBe('name');
    expect(urlParams.has('page')).toBe(false);
    expect(urlParams.get('keep')).toBe('me');
    expect(result.current.sorting.state).toEqual([{ id: 'name', desc: false }]);

    // Updater form is resolved against the current (URL) sorting.
    act(() => result.current.sorting.set((prev) => prev.map((s) => ({ ...s, desc: !s.desc }))));
    expect(urlParams.get('sort')).toBe('-name');

    act(() => result.current.pagination.set({ pageIndex: 3, pageSize: 50 }));
    act(() => result.current.sorting.set(defaultSort));
    expect(urlParams.has('sort')).toBe(false);
    expect(urlParams.has('page')).toBe(false);
    expect(result.current.sorting.state).toEqual(defaultSort);

    // Clearing is explicit: an empty `sort` param, not a fallback to the default.
    act(() => result.current.sorting.set([{ id: 'name', desc: false }]));
    act(() => result.current.sorting.set([]));
    expect(urlParams.get('sort')).toBe('');
    expect(result.current.sorting.state).toEqual([]);
    act(() => result.current.sorting.set(defaultSort));
    expect(urlParams.has('sort')).toBe(false);
  });

  it('single-sort keeps only the primary column when writing; multiSort keeps the ordered list', () => {
    const { result: single } = setup();
    act(() =>
      single.current.sorting.set([
        { id: 'a', desc: true },
        { id: 'b', desc: false },
      ])
    );
    expect(urlParams.get('sort')).toBe('-a');

    const { result: multi } = setup({}, { multiSort: true });
    act(() =>
      multi.current.sorting.set([
        { id: 'cost_usd.mean', desc: true },
        { id: 'name', desc: false },
      ])
    );
    expect(urlParams.get('sort')).toBe('-cost_usd.mean,name');
    expect(multi.current.sorting.state).toEqual([
      { id: 'cost_usd.mean', desc: true },
      { id: 'name', desc: false },
    ]);

    act(() => multi.current.sorting.set((prev) => [...prev, { id: 'created', desc: true }]));
    expect(urlParams.get('sort')).toBe('-cost_usd.mean,name,-created');
  });

  it('search writes the URL, resets the page, clears selection, and feeds apiFilter.searchText', () => {
    const { result } = setup({ page: '4', keep: 'me' });
    expect(result.current.apiFilter).toEqual({});

    act(() => result.current.rowSelection.set({ r1: true }));
    act(() => result.current.searchBar.set('llama'));
    expect(urlParams.get('s')).toBe('llama');
    expect(urlParams.has('page')).toBe(false);
    expect(urlParams.get('keep')).toBe('me');
    expect(result.current.searchBar.state).toBe('llama');
    expect(result.current.apiFilter).toEqual({ searchText: 'llama' });
    expect(result.current.rowSelection.state).toEqual({});

    act(() => result.current.searchBar.set((prev) => `${prev}-3`));
    expect(urlParams.get('s')).toBe('llama-3');

    act(() => result.current.searchBar.set(''));
    expect(urlParams.has('s')).toBe(false);
    expect(result.current.apiFilter).toEqual({});

    // An empty ?s= is not a search.
    expect(setup({ s: '' }).result.current.apiFilter).toEqual({});
  });

  it('column filters round-trip through the URL, reset the page, clear selection, and tolerate bad input', () => {
    const { result } = setup({ page: '4' });

    act(() => result.current.rowSelection.set({ r1: true }));
    act(() =>
      result.current.columnFiltering.set([
        { id: 'storage_type', value: 's3' },
        { id: 'customization_type', value: { lora: true } },
      ])
    );
    expect(decodeColumnFiltersParam(urlParams.get('filters'))).toEqual([
      { id: 'storage_type', value: 's3' },
      { id: 'customization_type', value: { lora: true } },
    ]);
    expect(result.current.columnFiltering.state).toEqual([
      { id: 'storage_type', value: 's3' },
      { id: 'customization_type', value: { lora: true } },
    ]);

    expect(urlParams.has('page')).toBe(false);
    expect(result.current.rowSelection.state).toEqual({});

    act(() =>
      result.current.columnFiltering.set((prev) => prev.filter((f) => f.id !== 'storage_type'))
    );
    expect(result.current.columnFiltering.state).toEqual([
      { id: 'customization_type', value: { lora: true } },
    ]);

    act(() => result.current.columnFiltering.set([]));
    expect(urlParams.has('filters')).toBe(false);

    expect(setup({ filters: 'not-json' }).result.current.columnFiltering.state).toEqual([]);
  });

  it('applies defaultColumnFilters without writing them to the URL', () => {
    const defaultColumnFilters = [{ id: 'started_at', value: { $gte: '2026-01-01' } }];
    const { result } = setup({}, { defaultColumnFilters });

    expect(urlParams.has('filters')).toBe(false);
    expect(result.current.columnFiltering.state).toEqual(defaultColumnFilters);
    expect(result.current.apiFilter.filter).toEqual({ started_at: { $gte: '2026-01-01' } });

    act(() =>
      result.current.columnFiltering.set((prev) => [...prev, { id: 'status', value: 'ok' }])
    );
    expect(decodeColumnFiltersParam(urlParams.get('filters'))).toEqual([
      ...defaultColumnFilters,
      { id: 'status', value: 'ok' },
    ]);

    act(() => result.current.columnFiltering.set(defaultColumnFilters));
    expect(urlParams.has('filters')).toBe(false);
  });

  it('keeps cleared defaultColumnFilters off with an empty filters param', () => {
    const defaultColumnFilters = [{ id: 'started_at', value: { $gte: '2026-01-01' } }];
    const { result } = setup({}, { defaultColumnFilters });

    act(() => result.current.columnFiltering.set([]));
    expect(urlParams.get('filters')).toBe('');
    expect(result.current.columnFiltering.state).toEqual([]);

    act(() => result.current.columnFiltering.set(defaultColumnFilters));
    act(() => result.current.resetFilters());
    expect(urlParams.get('filters')).toBe('');
    expect(result.current.columnFiltering.state).toEqual([]);

    expect(
      setup({ filters: '' }, { defaultColumnFilters }).result.current.columnFiltering.state
    ).toEqual([]);
  });

  it('builds apiFilter from filters and search, dropping empty values and applying filterFieldMap', () => {
    const query = {
      s: 'query',
      ...filtersParam([
        { id: 'storage_type', value: 's3' },
        { id: 'empty', value: '' },
        { id: 'empty_multi', value: {} },
        { id: 'customization_type', value: { lora: true, full: true } },
        { id: 'latency_ms', value: { $gte: 5, $lte: 10 } },
        { id: 'evaluator-accuracy', value: { $gte: 0.8 } },
      ]),
    };

    expect(setup(query).result.current.apiFilter).toEqual({
      searchText: 'query',
      filter: {
        storage_type: 's3',
        customization_type: { lora: true, full: true },
        latency_ms: { $gte: 5, $lte: 10 },
        'evaluator-accuracy': { $gte: 0.8 },
      },
    });

    // Record form: mapped ids are remapped, unmapped ids stay under their own id.
    expect(
      setup(query, { filterFieldMap: { latency_ms: 'latency_ms.mean' } }).result.current.apiFilter
        .filter
    ).toEqual({
      storage_type: 's3',
      customization_type: { lora: true, full: true },
      'latency_ms.mean': { $gte: 5, $lte: 10 },
      'evaluator-accuracy': { $gte: 0.8 },
    });

    // Function form: a dynamic id pattern, with undefined meaning "use the id as-is".
    expect(
      setup(query, {
        filterFieldMap: (id) => {
          const match = id.match(/^evaluator-(.+)$/);
          return match ? `evaluators.${match[1]}.mean` : undefined;
        },
      }).result.current.apiFilter.filter
    ).toEqual({
      storage_type: 's3',
      customization_type: { lora: true, full: true },
      latency_ms: { $gte: 5, $lte: 10 },
      'evaluators.accuracy.mean': { $gte: 0.8 },
    });
  });

  it('resetPagination goes back to page 1 and clears selection; page size is kept', () => {
    const { result } = setup({ page: '3', page_size: '25', s: 'llama' });

    act(() => result.current.rowSelection.set({ r1: true }));
    act(() => result.current.resetPagination());
    expect(result.current.pagination.state).toEqual({ pageIndex: 0, pageSize: 25 });
    expect(urlParams.has('page')).toBe(false);
    expect(urlParams.get('page_size')).toBe('25');
    expect(urlParams.get('s')).toBe('llama');
    expect(result.current.rowSelection.state).toEqual({});
  });

  it('keeps both changes when search and filters are cleared together (#4897)', () => {
    const { result } = setup({
      page: '3',
      sort: '-name',
      s: 'llama',
      ...filtersParam([{ id: 'type', value: 's3' }]),
    });

    act(() => result.current.rowSelection.set({ r1: true }));
    act(() => result.current.resetFilters());

    expect(urlParams.has('s')).toBe(false);
    expect(urlParams.has('filters')).toBe(false);
    expect(urlParams.has('page')).toBe(false);
    expect(urlParams.get('sort')).toBe('-name');
    expect(result.current.searchBar.state).toBe('');
    expect(result.current.columnFiltering.state).toEqual([]);
    expect(result.current.apiFilter).toEqual({});
    expect(result.current.rowSelection.state).toEqual({});
  });

  it('keeps both writes when search and filters are cleared in separate setters in one tick (#4897)', () => {
    const { result } = setup({
      page: '3',
      s: 'llama',
      ...filtersParam([{ id: 'type', value: 's3' }]),
    });

    act(() => {
      result.current.columnFiltering.set([]);
      result.current.searchBar.set('');
    });

    expect(urlParams.has('s')).toBe(false);
    expect(urlParams.has('filters')).toBe(false);
    expect(urlParams.has('page')).toBe(false);
    expect(result.current.apiFilter).toEqual({});
  });

  it('keeps setter identities across URL changes so DebouncedTextInput does not replay edits', () => {
    const { result } = setup({}, { defaultSort: [{ id: 'name', desc: false }] });
    const before = [
      result.current.searchBar.set,
      result.current.columnFiltering.set,
      result.current.sorting.set,
      result.current.pagination.goToFirstPage,
      result.current.pagination.set,
      result.current.tab.set,
    ];

    act(() => result.current.pagination.set({ pageIndex: 1, pageSize: 50 }));
    act(() => result.current.rowSelection.set({ r1: true }));
    act(() => result.current.searchBar.set('llama'));

    expect([
      result.current.searchBar.set,
      result.current.columnFiltering.set,
      result.current.sorting.set,
      result.current.pagination.goToFirstPage,
      result.current.pagination.set,
      result.current.tab.set,
    ]).toEqual(before);
  });

  it('clears a selection made in the same event as resetPagination', () => {
    const { result } = setup({ page: '3' });
    act(() => {
      result.current.rowSelection.set({ r1: true });
      result.current.resetPagination();
    });
    expect(result.current.rowSelection.state).toEqual({});
  });

  it('clears selection when search, filters or tab change from outside the hook', () => {
    const { result } = setup({ page: '3' }, { defaultTab: 'all' });

    const changes: Record<string, string>[] = [
      { s: 'llama' },
      { tab: 'accepted' },
      filtersParam([{ id: 'a', value: 1 }]),
    ];
    for (const change of changes) {
      act(() => result.current.rowSelection.set({ r1: true }));
      act(() =>
        setUrlParams((prev) => new URLSearchParams({ ...Object.fromEntries(prev), ...change }))
      );
      expect(result.current.rowSelection.state).toEqual({});
    }

    act(() => result.current.rowSelection.set({ r1: true }));
    act(() =>
      setUrlParams((prev) => new URLSearchParams({ ...Object.fromEntries(prev), page: '4' }))
    );
    expect(result.current.rowSelection.state).toEqual({ r1: true });
  });

  it('keeps sorting.state stable across renders when defaultSort is an inline array', () => {
    const { result, rerender } = renderHook(
      () => useStudioDataViewState({ defaultSort: [{ id: 'name', desc: false }] }),
      {
        wrapper: ({ children }) => (
          <MemoryRouter>
            <UrlCapture>{children}</UrlCapture>
          </MemoryRouter>
        ),
      }
    );
    const first = result.current.sorting.state;
    rerender();
    expect(result.current.sorting.state).toBe(first);
  });

  it('resetFilters from a later page clears selection even with no filters to remove', () => {
    const { result } = setup({ page: '3' });

    act(() => result.current.rowSelection.set({ r1: true }));
    act(() => result.current.resetFilters());

    expect(urlParams.get('page')).toBeNull();
    expect(result.current.rowSelection.state).toEqual({});
  });

  it('without defaultTab the tab stays local and the URL tab param is ignored', () => {
    const { result } = setup({ tab: 'traces', page: '3' }, { tab: 'accepted' });
    expect(result.current.tab.state).toBe('accepted');

    act(() => result.current.rowSelection.set({ r1: true }));
    act(() => result.current.tab.set('rejected'));
    expect(result.current.tab.state).toBe('rejected');
    expect(urlParams.get('tab')).toBe('traces');
    expect(urlParams.get('page')).toBe('3');
    expect(result.current.rowSelection.state).toEqual({});
  });

  it('with defaultTab the tab lives in the URL; changing it resets the page and clears selection', () => {
    expect(setup({}, { defaultTab: 'all' }).result.current.tab.state).toBe('all');
    expect(setup({ tab: 'accepted' }, { defaultTab: 'all' }).result.current.tab.state).toBe(
      'accepted'
    );

    const { result } = setup({ page: '3' }, { defaultTab: 'all' });
    act(() => result.current.rowSelection.set({ r1: true }));
    act(() => result.current.tab.set('accepted'));
    expect(result.current.tab.state).toBe('accepted');
    expect(urlParams.get('tab')).toBe('accepted');
    expect(urlParams.has('page')).toBe(false);
    expect(result.current.rowSelection.state).toEqual({});

    act(() => result.current.tab.set('all'));
    expect(urlParams.has('tab')).toBe(false);
    expect(result.current.tab.state).toBe('all');

    act(() => setUrlParams({ tab: 'rejected' }));
    expect(result.current.tab.state).toBe('rejected');
  });

  it('keeps DataView-owned slices local: column pinning defaults and overrides', () => {
    expect(setup().result.current.columnPinning.state).toEqual({
      left: ['row-selection'],
      right: ['row-actions'],
    });
    expect(
      setup({}, { columnPinning: { left: ['custom-col'], right: [] } }).result.current.columnPinning
        .state
    ).toEqual({ left: ['custom-col'], right: [] });

    const { result } = setup({ keep: 'me' });
    act(() => result.current.columnVisibility.set({ name: false }));
    expect(result.current.columnVisibility.state).toEqual({ name: false });
    expect(urlParams.toString()).toBe('keep=me');
  });
});
