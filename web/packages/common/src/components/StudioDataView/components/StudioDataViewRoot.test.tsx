// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import * as DataView from '@nemo/common/src/components/DataView';
import { StudioDataViewRoot } from '@nemo/common/src/components/StudioDataView/components/StudioDataViewRoot';
import {
  numberRangeFilter,
  type NumberRangeFilterValue,
} from '@nemo/common/src/components/StudioDataView/utils/numberRangeFilter';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { type ComponentProps, useCallback, useState } from 'react';

interface Item {
  id: string;
  name: string;
  score?: number;
}

type MakeColumns = ComponentProps<typeof StudioDataViewRoot<Item>>['makeColumns'];
type RowActions = DataView.RowActionsCellProps<Item>['rowActions'];

const ITEMS: Item[] = [
  { id: '1', name: 'low', score: 1 },
  { id: '2', name: 'middle', score: 5 },
  { id: '3', name: 'high', score: 10 },
  { id: '4', name: 'missing' },
];

const Harness = ({
  makeColumns,
  range,
}: {
  makeColumns: MakeColumns;
  range?: NumberRangeFilterValue;
}) => {
  const state = DataView.useDataViewState({
    columnFilters: range ? [{ id: 'score', value: range }] : [],
  });
  return (
    <StudioDataViewRoot data={ITEMS} makeColumns={makeColumns} state={state}>
      <DataView.TableContent />
    </StudioDataViewRoot>
  );
};

const makeScoreColumns: MakeColumns = ({ accessor }) => [
  accessor('name', { header: 'Name' }),
  accessor('score', { header: 'Score', meta: { filter: numberRangeFilter('Score') } }),
];

const makeActionColumns =
  (rowActions?: RowActions): MakeColumns =>
  ({ accessor }, { rowActionsColumn }) => [
    accessor('name', { header: 'Name' }),
    rowActionsColumn({ rowActions }),
  ];

const visibleNames = () =>
  ITEMS.map((item) => item.name).filter((name) => screen.queryByText(name) !== null);

const ColumnUpdateHarness = ({ dataMode }: { dataMode: 'auto' | 'sort-filter-only' }) => {
  const [label, setLabel] = useState('old');
  const state = DataView.useDataViewState({
    expansion: { 3: true },
    pagination: { pageIndex: 1, pageSize: 2 },
  });
  const makeColumns = useCallback<MakeColumns>(
    ({ accessor }) => [
      accessor('name', {
        header: () => `${label} header`,
        cell: ({ getValue }) => `${label} ${getValue()}`,
      }),
    ],
    [label]
  );
  return (
    <>
      <button type="button" onClick={() => setLabel('new')}>
        Update columns
      </button>
      <output>{JSON.stringify([state.pagination.state.pageIndex, state.expansion.state])}</output>
      <StudioDataViewRoot
        data={ITEMS}
        makeColumns={makeColumns}
        state={state}
        {...(dataMode === 'auto' ? { dataMode } : { dataMode, totalCount: ITEMS.length })}
      >
        <DataView.TableContent />
      </StudioDataViewRoot>
    </>
  );
};

const HeaderFilterHarness = ({
  makeColumns,
  requestStatus,
}: {
  makeColumns: MakeColumns;
  requestStatus?: DataView.QueryStatus;
}) => {
  const state = DataView.useDataViewState();
  return (
    <StudioDataViewRoot
      data={ITEMS}
      makeColumns={makeColumns}
      requestStatus={requestStatus}
      state={state}
    >
      <DataView.TableContent showColumnHeaderFilters />
    </StudioDataViewRoot>
  );
};

const makeSelectColumns =
  (type: 'single-select' | 'multi-select'): MakeColumns =>
  ({ accessor }) => [
    accessor('name', { header: 'Name' }),
    accessor('score', { header: 'Score', meta: { filter: { type } } }),
  ];

const makeSingleSelectColumns = makeSelectColumns('single-select');
const makeMultiSelectColumns = makeSelectColumns('multi-select');

const makeUnfilterableColumns: MakeColumns = ({ accessor }) => [
  accessor('name', { header: 'Name', meta: { filter: { type: 'text' } } }),
  accessor('score', {
    header: 'Score',
    enableColumnFilter: false,
    meta: { filter: { type: 'text' } },
  }),
];

describe('StudioDataViewRoot', () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it.each(['auto', 'sort-filter-only'] as const)(
    'updates cells and headers when only the columns change, keeping the page in %s mode',
    async (dataMode) => {
      const user = userEvent.setup();
      render(<ColumnUpdateHarness dataMode={dataMode} />);
      expect(screen.getByText('old high')).toBeInTheDocument();

      await user.click(screen.getByRole('button', { name: 'Update columns' }));

      expect(await screen.findByText('new high')).toBeInTheDocument();
      expect(screen.getByText('new header')).toBeInTheDocument();
      expect(screen.queryByText(/^old/)).not.toBeInTheDocument();
      expect(screen.getByRole('status')).toHaveTextContent('[1,{"3":true}]');
    }
  );

  it.each<[string, NumberRangeFilterValue, string[]]>([
    ['a closed range', { $gte: 1, $lte: 5 }, ['low', 'middle']],
    ['a lower bound', { $gte: 5 }, ['middle', 'high']],
    ['an upper bound', { $lte: 5 }, ['low', 'middle']],
  ])('filters number-range columns by %s', (_name, range, expected) => {
    render(<Harness makeColumns={makeScoreColumns} range={range} />);

    expect(visibleNames()).toEqual(expected);
  });

  it('keeps a filterFn set on a number-range column', () => {
    const makeColumns: MakeColumns = ({ accessor }) => [
      accessor('name', { header: 'Name' }),
      accessor('score', {
        header: 'Score',
        filterFn: (row) => row.original.name === 'high',
        meta: { filter: numberRangeFilter('Score') },
      }),
    ];
    render(<Harness makeColumns={makeColumns} range={{ $gte: 1, $lte: 5 }} />);

    expect(visibleNames()).toEqual(['high']);
  });

  it.each<[string, RowActions]>([
    ['only dividers', () => [{ kind: 'divider' }]],
    ['an empty list', () => []],
    ['nothing', () => undefined],
    ['no rowActions', undefined],
  ])('hides the row actions menu for %s', (_name, rowActions) => {
    render(<Harness makeColumns={makeActionColumns(rowActions)} />);

    expect(visibleNames()).toHaveLength(ITEMS.length);
    expect(screen.queryByRole('button', { name: 'Row Actions' })).not.toBeInTheDocument();
  });

  it('passes the row to rowActions and shows the menu when it has an action', async () => {
    const user = userEvent.setup();
    render(
      <Harness
        makeColumns={makeActionColumns((item) =>
          item.id === '1'
            ? [{ children: `Edit ${item.name}` }, { kind: 'divider' }]
            : [{ kind: 'divider' }]
        )}
      />
    );

    await user.click(screen.getByRole('button', { name: 'Row Actions' }));

    expect(await screen.findByRole('menuitem', { name: 'Edit low' })).toBeInTheDocument();
  });

  it.each([
    ['single-select', makeSingleSelectColumns],
    ['multi-select', makeMultiSelectColumns],
  ])('filters by a number picked from generated %s options', async (_type, makeColumns) => {
    vi.spyOn(console, 'warn').mockImplementation(() => undefined);
    const user = userEvent.setup();
    render(<HeaderFilterHarness makeColumns={makeColumns} />);

    await user.click(screen.getByRole('button', { name: 'Filter by Score' }));
    const menu = within(await screen.findByRole('menu'));
    await user.click(menu.getByText('5'));
    await user.click(menu.getByText('Apply Filter'));

    await waitFor(() => expect(visibleNames()).toEqual(['middle']));
  });

  it('builds select options as strings and skips missing values', () => {
    let options: DataView.FilterItem[] | undefined;
    const OptionsProbe = () => {
      const { table } = DataView.useInnerDataViewContext();
      const column = table.getColumn('score');
      const filter = column?.columnDef.meta?.filter;
      if (column && filter?.type === 'single-select') {
        options = filter.optionsBuilder?.(column);
      }
      return null;
    };
    const ProbeHarness = () => {
      const state = DataView.useDataViewState();
      return (
        <StudioDataViewRoot data={ITEMS} makeColumns={makeSingleSelectColumns} state={state}>
          <OptionsProbe />
        </StudioDataViewRoot>
      );
    };
    render(<ProbeHarness />);

    expect(options).toEqual([{ value: '1' }, { value: '10' }, { value: '5' }]);
  });

  it('keeps enableColumnFilter off on a column that has a filter', () => {
    render(<HeaderFilterHarness makeColumns={makeUnfilterableColumns} />);

    expect(screen.getByRole('button', { name: 'Filter by Name' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Filter by Score' })).not.toBeInTheDocument();
  });

  it('shows header filters once loading ends', () => {
    const { rerender } = render(
      <HeaderFilterHarness makeColumns={makeSingleSelectColumns} requestStatus="loading" />
    );
    expect(screen.queryByRole('button', { name: 'Filter by Score' })).not.toBeInTheDocument();

    rerender(<HeaderFilterHarness makeColumns={makeSingleSelectColumns} requestStatus="success" />);

    expect(screen.getByRole('button', { name: 'Filter by Score' })).toBeInTheDocument();
  });
});
