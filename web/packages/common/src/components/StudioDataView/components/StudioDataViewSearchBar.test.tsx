// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import * as DataView from '@nemo/common/src/components/DataView';
import { StudioDataViewSearchBar } from '@nemo/common/src/components/StudioDataView/components/StudioDataViewSearchBar';
import { act, fireEvent, render, screen } from '@testing-library/react';

const DEBOUNCE_MS = 200;
const DATA = Array.from({ length: 6 }, (_, index) => ({ id: `${index}`, name: `row ${index}` }));

interface HarnessProps {
  onState: (state: DataView.DataViewState) => void;
  searchBar?: DataView.DataViewState['searchBar'];
}

const Harness = ({ onState, searchBar }: HarnessProps) => {
  const state = DataView.useDataViewState({
    pagination: { pageIndex: 1, pageSize: 2 },
    searchBar: 'row',
  });
  onState(state);
  return (
    <DataView.Root
      data={DATA}
      dataMode="manual"
      makeColumns={({ accessor }) => [accessor('name', { header: 'Name' })]}
      state={searchBar ? { ...state, searchBar } : state}
      totalCount={DATA.length}
    >
      <DataView.Toolbar>
        <StudioDataViewSearchBar debounce={DEBOUNCE_MS} />
      </DataView.Toolbar>
    </DataView.Root>
  );
};

const advance = (ms: number) => {
  act(() => {
    vi.advanceTimersByTime(ms);
  });
};

describe('StudioDataViewSearchBar', () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('keeps the current page and search when it mounts', () => {
    const onState = vi.fn<(state: DataView.DataViewState) => void>();
    render(<Harness onState={onState} />);

    advance(DEBOUNCE_MS * 2);

    const state = onState.mock.lastCall?.[0];
    expect(state?.searchBar.state).toBe('row');
    expect(state?.pagination.state.pageIndex).toBe(1);
  });

  it('updates the search and returns to the first page after the user types', () => {
    const onState = vi.fn<(state: DataView.DataViewState) => void>();
    render(<Harness onState={onState} />);

    fireEvent.change(screen.getByPlaceholderText('Search table'), { target: { value: 'row 1' } });
    advance(DEBOUNCE_MS);

    const state = onState.mock.lastCall?.[0];
    expect(state?.searchBar.state).toBe('row 1');
    expect(state?.pagination.state.pageIndex).toBe(0);
  });

  it('keeps the current page when the search changes from outside after the user types', () => {
    const onState = vi.fn<(state: DataView.DataViewState) => void>();
    render(<Harness onState={onState} />);

    fireEvent.change(screen.getByPlaceholderText('Search table'), { target: { value: 'row 1' } });
    advance(DEBOUNCE_MS);
    act(() => {
      const current = onState.mock.lastCall?.[0];
      current?.searchBar.set('row');
      current?.pagination.set((prev) => ({ ...prev, pageIndex: 1 }));
    });
    advance(DEBOUNCE_MS * 2);

    const state = onState.mock.lastCall?.[0];
    expect(state?.searchBar.state).toBe('row');
    expect(state?.pagination.state.pageIndex).toBe(1);
  });

  it('clears the search while the previous search is still pending', () => {
    const setSearch = vi.fn<DataView.DataViewState['searchBar']['set']>();
    render(<Harness onState={vi.fn()} searchBar={{ state: '', set: setSearch }} />);
    const input = screen.getByPlaceholderText('Search table');

    fireEvent.change(input, { target: { value: 'row 1' } });
    advance(DEBOUNCE_MS);
    fireEvent.change(input, { target: { value: '' } });
    advance(DEBOUNCE_MS);

    expect(setSearch.mock.calls).toEqual([['row 1'], ['']]);
  });
});
