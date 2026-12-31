// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import * as DataView from '@nemo/common/src/components/DataView';
import { StudioDataViewCard } from '@nemo/common/src/components/StudioDataView/components/StudioDataViewCard';
import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import type { ComponentProps } from 'react';

interface Agent {
  id: string;
  name: string;
  model: string;
  owner?: string;
  subRows?: Agent[];
}

const AGENTS: Agent[] = [
  { id: 'a-1', name: 'sql-analyst', model: 'meta/llama-3.1-70b-instruct', owner: 'data-team' },
  { id: 'a-2', name: 'hr-policy-qa', model: 'meta/llama-3.1-8b-instruct' },
];

type MakeColumns = ComponentProps<typeof DataView.Root<Agent>>['makeColumns'];

const dataColumns: MakeColumns = ({ accessor }) => [
  accessor('name', { header: 'Name' }),
  accessor('model', { header: () => <span>Model</span> }),
  accessor('owner', { cell: ({ getValue }) => getValue() ?? '-' }),
];

const withCardTitle: MakeColumns = ({ accessor }) => [
  accessor('model', { header: 'Model' }),
  accessor('name', { header: 'Name', meta: { cardTitle: true } }),
  accessor('owner', { header: 'Owner' }),
];

const withSelectionAndActions: MakeColumns = (helper, prebuilt) => [
  prebuilt.rowSelectionColumn<Agent>(),
  ...dataColumns(helper, prebuilt),
  prebuilt.rowActionsColumn<Agent>({
    cell: ({ row }) => <button type="button">Actions for {row.original.name}</button>,
  }),
];

function Harness({
  makeColumns,
  columnVisibility,
  data = AGENTS,
}: {
  makeColumns: MakeColumns;
  columnVisibility?: Record<string, boolean>;
  data?: Agent[];
}) {
  const state = DataView.useDataViewState({
    displayMode: 'card',
    columnVisibility,
    expansion: true,
  });
  return (
    <DataView.Root
      dataMode="manual"
      state={state}
      data={data}
      totalCount={data.length}
      makeColumns={makeColumns}
    >
      <DataView.CustomContent<Agent> value="card">
        {({ rows }) => (
          <>
            {rows.map((row) => (
              <StudioDataViewCard key={row.id} row={row} />
            ))}
          </>
        )}
      </DataView.CustomContent>
    </DataView.Root>
  );
}

const getCard = (title: string) => {
  const card = screen
    .getAllByTestId('studio-data-view-card')
    .find((element) => within(element).queryByText(title));
  if (!card) {
    throw new Error(`No card titled ${title}`);
  }
  return card;
};

const getFields = (card: HTMLElement) => {
  const values = within(card).getAllByRole('definition');
  return within(card)
    .getAllByRole('term')
    .map((term, index) => [term.textContent, values[index]?.textContent]);
};

describe('StudioDataViewCard', () => {
  it('renders the first data column as the title and the other columns as fields', () => {
    render(<Harness makeColumns={dataColumns} />);

    expect(screen.getAllByTestId('studio-data-view-card')).toHaveLength(2);
    const card = getCard('sql-analyst');
    expect(getFields(card)).toEqual([
      ['Model', 'meta/llama-3.1-70b-instruct'],
      ['owner', 'data-team'],
    ]);
    expect(within(card).queryByRole('term', { name: 'Name' })).not.toBeInTheDocument();
  });

  it('renders empty values through the column cell', () => {
    render(<Harness makeColumns={dataColumns} />);

    expect(getFields(getCard('hr-policy-qa'))).toContainEqual(['owner', '-']);
  });

  it('leaves out hidden columns', () => {
    render(<Harness makeColumns={dataColumns} columnVisibility={{ model: false }} />);

    expect(getFields(getCard('sql-analyst'))).toEqual([['owner', 'data-team']]);
  });

  it('places the selection checkbox before the title and the actions after it', () => {
    render(<Harness makeColumns={withSelectionAndActions} />);

    const card = getCard('sql-analyst');
    const checkbox = within(card).getByRole('checkbox');
    const title = within(card).getByText('sql-analyst');
    const actions = within(card).getByRole('button', { name: 'Actions for sql-analyst' });
    expect(checkbox.compareDocumentPosition(title)).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
    expect(title.compareDocumentPosition(actions)).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
    expect(getFields(card).map(([label]) => label)).toEqual(['Model', 'owner']);
  });

  it('shows the selected state when its row is selected', async () => {
    const user = userEvent.setup();
    render(<Harness makeColumns={withSelectionAndActions} />);

    const card = getCard('sql-analyst');
    expect(card).not.toHaveClass('nv-card-root--selected');

    await user.click(within(card).getByRole('checkbox'));

    expect(getCard('sql-analyst')).toHaveClass('nv-card-root--selected');
    expect(getCard('hr-policy-qa')).not.toHaveClass('nv-card-root--selected');
  });

  it('leaves out the sub-rows of expanded rows', () => {
    const [first, second] = AGENTS;
    render(
      <Harness
        makeColumns={dataColumns}
        data={[
          {
            ...first,
            subRows: [{ id: 'a-1-1', name: 'sql-analyst-v2', model: 'meta/llama-3.1-8b-instruct' }],
          },
          second,
        ]}
      />
    );

    expect(screen.getAllByTestId('studio-data-view-card')).toHaveLength(2);
    expect(screen.queryByText('sql-analyst-v2')).not.toBeInTheDocument();
  });

  it('renders the column marked as the card title as the title', () => {
    render(<Harness makeColumns={withCardTitle} />);

    expect(getFields(getCard('sql-analyst'))).toEqual([
      ['Model', 'meta/llama-3.1-70b-instruct'],
      ['Owner', 'data-team'],
    ]);
  });

  it('keeps the card title when its column is hidden', () => {
    render(<Harness makeColumns={withCardTitle} columnVisibility={{ name: false }} />);

    expect(getFields(getCard('sql-analyst'))).toEqual([
      ['Model', 'meta/llama-3.1-70b-instruct'],
      ['Owner', 'data-team'],
    ]);
  });
});
