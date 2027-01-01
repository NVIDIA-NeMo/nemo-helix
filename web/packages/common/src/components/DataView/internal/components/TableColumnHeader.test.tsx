// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { TableColumnHeader } from '@nemo/common/src/components/DataView/internal/components/TableColumnHeader';
import {
  DataViewContext,
  type DataViewContextStore,
} from '@nemo/common/src/components/DataView/internal/state/context';
import { TableHead, TableRoot, TableRow } from '@nvidia/foundations-react-core';
import {
  getCoreRowModel,
  getSortedRowModel,
  useReactTable,
  type ColumnDef,
} from '@tanstack/react-table';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

interface Row {
  name: string;
  type: string;
}

const columns: ColumnDef<Row>[] = [
  { accessorKey: 'name', header: 'Name' },
  { accessorKey: 'type', header: 'Type', enableSorting: false },
];

function Harness({ loading = false }: { loading?: boolean }) {
  const table = useReactTable({
    data: [{ name: 'a', type: 'x' }],
    columns,
    getCoreRowModel: getCoreRowModel(),
    getSortedRowModel: getSortedRowModel(),
  });
  const store = {
    isDataViewLoadingState: loading,
    isDataViewErrorState: false,
  } as DataViewContextStore;
  return (
    <DataViewContext value={store}>
      <TableRoot>
        <TableHead>
          {table.getHeaderGroups().map((group) => (
            <TableRow key={group.id}>
              {group.headers.map((header) => (
                <TableColumnHeader key={header.id} header={header} />
              ))}
            </TableRow>
          ))}
        </TableHead>
      </TableRoot>
    </DataViewContext>
  );
}

describe('TableColumnHeader', () => {
  it('renders a sortable column as a KUI sort button that cycles aria-sort', async () => {
    render(<Harness />);
    const nameHeader = screen.getByRole('columnheader', { name: 'Name' });
    expect(nameHeader).toHaveAttribute('aria-sort', 'none');

    await userEvent.click(screen.getByRole('button', { name: 'Name' }));
    expect(nameHeader).toHaveAttribute('aria-sort', 'ascending');

    await userEvent.click(screen.getByRole('button', { name: 'Name' }));
    expect(nameHeader).toHaveAttribute('aria-sort', 'descending');
  });

  it('renders a non-sortable column as plain text without aria-sort', () => {
    render(<Harness />);
    const typeHeader = screen.getByRole('columnheader', { name: 'Type' });
    expect(typeHeader).not.toHaveAttribute('aria-sort');
    expect(screen.queryByRole('button', { name: 'Type' })).not.toBeInTheDocument();
  });

  it('drops the sort control while the data view is loading', () => {
    render(<Harness loading />);
    expect(screen.getByRole('columnheader', { name: 'Name' })).not.toHaveAttribute('aria-sort');
    expect(screen.queryByRole('button', { name: 'Name' })).not.toBeInTheDocument();
  });
});
