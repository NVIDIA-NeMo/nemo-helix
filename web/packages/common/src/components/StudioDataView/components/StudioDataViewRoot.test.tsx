// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import * as DataView from '@nemo/common/src/components/DataView';
import { StudioDataViewRoot } from '@nemo/common/src/components/StudioDataView/components/StudioDataViewRoot';
import {
  numberRangeFilter,
  type NumberRangeFilterValue,
} from '@nemo/common/src/components/StudioDataView/utils/numberRangeFilter';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import type { ComponentProps } from 'react';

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

describe('StudioDataViewRoot', () => {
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
});
