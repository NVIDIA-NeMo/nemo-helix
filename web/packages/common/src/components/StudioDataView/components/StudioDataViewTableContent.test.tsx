// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import * as DataView from '@nemo/common/src/components/DataView';
import {
  StudioDataViewTableContent,
  type StudioDataViewTableContentProps,
} from '@nemo/common/src/components/StudioDataView/components/StudioDataViewTableContent';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import type { ComponentProps } from 'react';

interface Item {
  id: string;
  name: string;
  type: string;
  score: number;
  subRows?: Item[];
}

type RootProps = ComponentProps<typeof DataView.Root<Item>>;
type StateOptions = Parameters<typeof DataView.useDataViewState>[0];

const GRIP = { name: 'Drag to reorder column' };
const COLUMN_WIDTH = 100;

const ITEMS: Item[] = [
  {
    id: '1',
    name: 'beta',
    type: 'x',
    score: 1,
    subRows: [{ id: '1a', name: 'child', type: 'x', score: 3 }],
  },
  { id: '2', name: 'alpha', type: 'y', score: 2 },
];

const makeColumns: RootProps['makeColumns'] = ({ accessor }, { rowSelectionColumn }) => [
  rowSelectionColumn(),
  accessor('name', { header: 'Name', enableSorting: true }),
  accessor('type', { header: 'Type' }),
  accessor('score', { header: 'Score' }),
];

const Harness = ({
  data = ITEMS,
  renderCustomRowExpansion,
  requestStatus,
  stateOptions,
  ...props
}: Pick<Partial<RootProps>, 'data' | 'renderCustomRowExpansion' | 'requestStatus'> &
  StudioDataViewTableContentProps & { stateOptions?: StateOptions }) => {
  const state = DataView.useDataViewState({
    columnPinning: { left: ['row-selection'] },
    ...stateOptions,
  });
  return (
    <DataView.Root
      data={data}
      makeColumns={makeColumns}
      renderCustomRowExpansion={renderCustomRowExpansion}
      requestStatus={requestStatus}
      state={state}
    >
      <StudioDataViewTableContent enableColumnReordering {...props} />
    </DataView.Root>
  );
};

const getHeaderNames = () =>
  screen
    .getAllByRole('columnheader')
    .map((header) => header.id.replace('data-view-column-', ''))
    .filter((id) => id !== 'row-selection');

const mockColumnRects = () =>
  vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (
    this: HTMLElement
  ) {
    const index = this instanceof HTMLTableCellElement ? this.cellIndex : 0;
    return new DOMRect(index * COLUMN_WIDTH, 0, COLUMN_WIDTH, 20);
  });

describe('StudioDataViewTableContent', () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('has no drag handles unless reordering is enabled', () => {
    render(<Harness enableColumnReordering={false} />);

    expect(screen.getByText('beta')).toBeInTheDocument();
    expect(screen.queryByRole('button', GRIP)).not.toBeInTheDocument();
  });

  it('adds a drag handle to every column that is not pinned', () => {
    render(<Harness />);

    const headers = screen.getAllByRole('columnheader');
    expect(headers).toHaveLength(4);
    expect(within(headers[0]).queryByRole('button', GRIP)).not.toBeInTheDocument();
    headers.slice(1).forEach((header) => {
      expect(within(header).getByRole('button', GRIP)).toBeInTheDocument();
    });
  });

  it('moves a column with the keyboard', async () => {
    mockColumnRects();
    render(<Harness />);
    expect(getHeaderNames()).toEqual(['name', 'type', 'score']);

    const typeHeader = screen.getByRole('columnheader', { name: /Type/ });
    const grip = within(typeHeader).getByRole('button', GRIP);
    grip.focus();
    fireEvent.keyDown(grip, { code: 'Space' });
    await waitFor(() => expect(grip).toHaveAttribute('aria-pressed', 'true'));
    fireEvent.keyDown(grip, { code: 'ArrowRight' });
    await screen.findByText(/type was moved over droppable area score/);
    fireEvent.keyDown(grip, { code: 'Space' });

    await waitFor(() => expect(getHeaderNames()).toEqual(['name', 'score', 'type']));
    const cells = within(screen.getAllByRole('row')[1]).getAllByRole('cell');
    expect(cells.slice(1).map((cell) => cell.textContent)).toEqual(['beta', '1', 'x']);
  });

  it('follows the saved column order', () => {
    render(<Harness stateOptions={{ columnOrder: ['row-selection', 'score', 'name', 'type'] }} />);

    expect(getHeaderNames()).toEqual(['score', 'name', 'type']);
  });

  it('sorts from the header', async () => {
    const user = userEvent.setup();
    render(<Harness />);
    const nameHeader = screen.getByRole('columnheader', { name: /Name/ });
    expect(nameHeader).toHaveAttribute('aria-sort', 'none');

    await user.click(within(nameHeader).getByText('Name'));

    expect(nameHeader).toHaveAttribute('aria-sort', 'ascending');
    expect(screen.getAllByRole('row')[1]).toHaveTextContent('alpha');
  });

  it('renders sub-rows and custom row expansion', () => {
    render(
      <Harness
        renderCustomRowExpansion={({ row }) => <div>Details for {row.original.name}</div>}
        stateOptions={{ expansion: { 1: true } }}
      />
    );

    expect(screen.getByText('Details for beta')).toBeInTheDocument();
    expect(screen.queryByText('Details for alpha')).not.toBeInTheDocument();
    expect(screen.getByRole('row', { name: /child/ })).toHaveAttribute('data-is-subrow', 'true');
  });

  it('limits the number of rows', () => {
    render(<Harness rowLimit={1} />);

    expect(screen.getByText('beta')).toBeInTheDocument();
    expect(screen.queryByText('alpha')).not.toBeInTheDocument();
  });

  it('renders the custom empty and error states', () => {
    const { rerender } = render(
      <Harness data={[]} renderEmptyState={() => <div>Nothing here</div>} />
    );
    expect(screen.getByText('Nothing here')).toBeInTheDocument();

    rerender(<Harness requestStatus="error" renderErrorState={() => <div>Failed</div>} />);
    expect(screen.getByText('Failed')).toBeInTheDocument();
    expect(screen.queryByText('beta')).not.toBeInTheDocument();
  });

  it('drops the drag handles while loading', () => {
    render(<Harness requestStatus="loading" />);

    expect(screen.getAllByRole('columnheader')).toHaveLength(4);
    expect(screen.queryByRole('button', GRIP)).not.toBeInTheDocument();
  });

  it('does not pass showColumnHeaderFilters to the table element when reordering', () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => undefined);
    render(<Harness showColumnHeaderFilters />);

    expect(screen.getAllByRole('button', GRIP)).toHaveLength(3);
    expect(consoleError).not.toHaveBeenCalled();
  });
});
