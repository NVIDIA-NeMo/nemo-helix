// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import * as DataView from '@nemo/common/src/components/DataView';
import { StudioDataViewPagination } from '@nemo/common/src/components/StudioDataView/components/StudioDataViewPagination';
import { render, screen } from '@testing-library/react';
import type { ComponentProps } from 'react';

interface Item {
  id: string;
  name: string;
}

const ITEMS: Item[] = [
  { id: '1', name: 'first' },
  { id: '2', name: 'second' },
];

type MakeColumns = ComponentProps<typeof DataView.Root<Item>>['makeColumns'];

const makeColumns: MakeColumns = ({ accessor }) => [accessor('name', { header: 'Name' })];

function Harness({
  data = ITEMS,
  ...props
}: { data?: Item[] } & Partial<ComponentProps<typeof StudioDataViewPagination>>) {
  const state = DataView.useDataViewState({ pagination: { pageIndex: 0, pageSize: 10 } });
  return (
    <DataView.Root
      dataMode="manual"
      state={state}
      data={data}
      totalCount={data.length}
      makeColumns={makeColumns}
    >
      <StudioDataViewPagination isEmpty={data.length === 0} data-testid="pagination" {...props} />
    </DataView.Root>
  );
}

describe('StudioDataViewPagination', () => {
  it('renders the page size control, item range and page navigation', () => {
    render(<Harness />);

    expect(screen.getByText('Items per page')).toBeInTheDocument();
    expect(screen.getByText('of 1')).toBeInTheDocument();
    expect(screen.getByText(/1\s*[–-]\s*2/)).toBeInTheDocument();
  });

  it('shows while empty and leaves out the item range', () => {
    render(<Harness data={[]} />);

    expect(screen.getByText('Items per page')).toBeInTheDocument();
    expect(screen.queryByText(/1\s*[–-]\s*2/)).not.toBeInTheDocument();
  });

  it('uses the default surface classes unless a className is passed', () => {
    const { unmount } = render(<Harness />);

    expect(screen.getByTestId('pagination')).toHaveClass('bg-surface-raised');
    unmount();

    render(<Harness className="custom-pagination" />);

    expect(screen.getByTestId('pagination')).toHaveClass('custom-pagination');
    expect(screen.getByTestId('pagination')).not.toHaveClass('bg-surface-raised');
  });
});
