// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import * as DataView from '@nemo/common/src/components/DataView';
import { act, fireEvent, render, screen } from '@testing-library/react';

const DEBOUNCE_MS = 200;
const DATA = Array.from({ length: 6 }, (_, index) => ({ id: `${index}`, name: `row ${index}` }));

const Harness = ({ onState }: { onState: (state: DataView.DataViewState) => void }) => {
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
      state={state}
      totalCount={DATA.length}
    >
      <DataView.Toolbar>
        <DataView.SearchBar debounce={DEBOUNCE_MS} />
      </DataView.Toolbar>
    </DataView.Root>
  );
};

const advance = (ms: number) => {
  act(() => {
    vi.advanceTimersByTime(ms);
  });
};

describe('DataView.SearchBar', () => {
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
});
