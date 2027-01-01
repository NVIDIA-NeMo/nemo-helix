// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import * as DataView from '@nemo/common/src/components/DataView';
import { ColumnFilterPanel } from '@nemo/common/src/components/StudioDataView/components/ColumnFilterPanel';
import { act, fireEvent, render, screen } from '@testing-library/react';

const DEBOUNCE_MS = 500;
const DATA = Array.from({ length: 6 }, (_, index) => ({ id: `${index}`, name: `row ${index}` }));

interface HarnessProps {
  columnFiltering?: DataView.DataViewState['columnFiltering'];
  filterValue?: string;
  onState: (state: DataView.DataViewState) => void;
}

const Harness = ({ columnFiltering, filterValue, onState }: HarnessProps) => {
  const state = DataView.useDataViewState({
    columnFilters: filterValue ? [{ id: 'name', value: filterValue }] : [],
    pagination: { pageIndex: 1, pageSize: 2 },
  });
  onState(state);
  return (
    <DataView.Root
      data={DATA}
      dataMode="manual"
      makeColumns={({ accessor }) => [
        accessor('name', { header: 'Name', meta: { filter: { type: 'text' } } }),
      ]}
      state={columnFiltering ? { ...state, columnFiltering } : state}
      totalCount={DATA.length}
    >
      <ColumnFilterPanel />
    </DataView.Root>
  );
};

const advance = (ms: number) => {
  act(() => {
    vi.advanceTimersByTime(ms);
  });
};

describe('TextFilterControl', () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('keeps the current page and filter when it mounts', () => {
    const onState = vi.fn<(state: DataView.DataViewState) => void>();
    render(<Harness filterValue="row" onState={onState} />);

    advance(DEBOUNCE_MS * 2);

    const state = onState.mock.lastCall?.[0];
    expect(state?.columnFiltering.state).toEqual([{ id: 'name', value: 'row' }]);
    expect(state?.pagination.state.pageIndex).toBe(1);
  });

  it('applies the filter and returns to the first page after the user types', () => {
    const onState = vi.fn<(state: DataView.DataViewState) => void>();
    render(<Harness onState={onState} />);

    fireEvent.change(screen.getByPlaceholderText('Filter'), { target: { value: 'row' } });
    advance(DEBOUNCE_MS);

    const state = onState.mock.lastCall?.[0];
    expect(state?.columnFiltering.state).toEqual([{ id: 'name', value: 'row' }]);
    expect(state?.pagination.state.pageIndex).toBe(0);
  });

  it('removes the filter when the user clears the input', () => {
    const onState = vi.fn<(state: DataView.DataViewState) => void>();
    render(<Harness filterValue="row" onState={onState} />);

    fireEvent.change(screen.getByPlaceholderText('Filter'), { target: { value: '' } });
    advance(DEBOUNCE_MS);

    expect(onState.mock.lastCall?.[0].columnFiltering.state).toEqual([]);
  });

  it('keeps the new page when the user changes page after filtering', () => {
    const onState = vi.fn<(state: DataView.DataViewState) => void>();
    render(<Harness onState={onState} />);

    fireEvent.change(screen.getByPlaceholderText('Filter'), { target: { value: 'row' } });
    advance(DEBOUNCE_MS);
    act(() => {
      onState.mock.lastCall?.[0].pagination.set((prev) => ({ ...prev, pageIndex: 1 }));
    });
    advance(DEBOUNCE_MS * 2);

    const state = onState.mock.lastCall?.[0];
    expect(state?.columnFiltering.state).toEqual([{ id: 'name', value: 'row' }]);
    expect(state?.pagination.state.pageIndex).toBe(1);
  });

  it('clears the filter while the previous filter is still pending', () => {
    let pending: DataView.TanstackTable.ColumnFiltersState = [];
    const setFilters: DataView.DataViewState['columnFiltering']['set'] = (next) => {
      pending = typeof next === 'function' ? next(pending) : next;
    };
    render(<Harness columnFiltering={{ state: [], set: setFilters }} onState={vi.fn()} />);
    const input = screen.getByPlaceholderText('Filter');

    fireEvent.change(input, { target: { value: 'row' } });
    advance(DEBOUNCE_MS);
    expect(pending).toEqual([{ id: 'name', value: 'row' }]);

    fireEvent.change(input, { target: { value: '' } });
    advance(DEBOUNCE_MS);
    expect(pending).toEqual([]);
  });
});
