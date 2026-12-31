// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import * as DataView from '@nemo/common/src/components/DataView';
import { StudioDataView } from '@nemo/common/src/components/StudioDataView/components/StudioDataView';
import { prefetchRoute } from '@nemo/common/src/utils/prefetchRoute';
import { fireEvent, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import type { ComponentProps } from 'react';

vi.mock('@nemo/common/src/utils/prefetchRoute', () => ({ prefetchRoute: vi.fn() }));

interface Agent {
  id: string;
  name: string;
  model: string;
  subRows?: Agent[];
}

const AGENTS: Agent[] = [
  { id: 'a-1', name: 'sql-analyst', model: 'meta/llama-3.1-70b-instruct' },
  { id: 'a-2', name: 'hr-policy-qa', model: 'meta/llama-3.1-8b-instruct' },
];

const NESTED_AGENTS: Agent[] = [
  AGENTS[0],
  {
    ...AGENTS[1],
    subRows: [{ id: 'a-2-1', name: 'hr-policy-qa-v2', model: 'meta/llama-3.1-405b-instruct' }],
  },
];

type StudioDataViewProps = ComponentProps<typeof StudioDataView<Agent>>;

const makeColumns: StudioDataViewProps['makeColumns'] = ({ accessor }, prebuilt) => [
  prebuilt.rowSelectionColumn<Agent>(),
  accessor('name', { header: 'Name' }),
  accessor('model', { header: 'Model' }),
  prebuilt.rowActionsColumn<Agent>({
    cell: ({ row }) => <button type="button">Actions for {row.original.name}</button>,
  }),
];

function Harness({
  displayMode = 'card',
  columnVisibility,
  data = AGENTS,
  ...props
}: Partial<StudioDataViewProps> & {
  displayMode?: 'card' | 'table';
  columnVisibility?: Record<string, boolean>;
  data?: Agent[];
}) {
  const dataViewState = DataView.useDataViewState({ displayMode, columnVisibility });
  return (
    <StudioDataView<Agent>
      dataViewState={dataViewState}
      makeColumns={makeColumns}
      cardView
      attributes={{ DataViewRoot: { data, totalCount: data.length } }}
      {...props}
    />
  );
}

const getCards = () => screen.getAllByTestId('studio-data-view-card');

const getCard = (name: string) => {
  const card = getCards().find((element) => within(element).queryByText(name));
  if (!card) {
    throw new Error(`No card for ${name}`);
  }
  return card;
};

const getOpenRowButtons = () => screen.getAllByRole('button', { name: 'Open row' });

describe('StudioDataView card view', () => {
  it('shows no layout toggle without cardView or renderCard', () => {
    render(<Harness displayMode="table" cardView={false} />);

    expect(screen.queryByRole('radiogroup', { name: 'View' })).not.toBeInTheDocument();
  });

  it('shows the table when the display mode is card but there is no card view', () => {
    render(<Harness displayMode="card" cardView={false} />);

    expect(screen.getByRole('table')).toBeInTheDocument();
    expect(screen.getByRole('row', { name: /sql-analyst/ })).toBeInTheDocument();
    expect(screen.queryByTestId('studio-data-view-card')).not.toBeInTheDocument();
  });

  it('switches from the table to cards with the layout toggle', async () => {
    const user = userEvent.setup();
    render(<Harness displayMode="table" />);

    expect(screen.getByRole('table')).toBeInTheDocument();
    expect(screen.queryByTestId('studio-data-view-card')).not.toBeInTheDocument();

    await user.click(screen.getByRole('radio', { name: 'Card view' }));

    expect(screen.queryByRole('table')).not.toBeInTheDocument();
    expect(getCards()).toHaveLength(2);
    expect(within(getCard('sql-analyst')).getByText('meta/llama-3.1-70b-instruct')).toBeVisible();
  });

  it('shows pagination below the cards', () => {
    render(<Harness />);

    expect(screen.getByText('Items per page')).toBeInTheDocument();
  });

  it('leaves hidden columns out of the cards', () => {
    render(<Harness columnVisibility={{ model: false }} />);

    expect(within(getCard('sql-analyst')).queryByText('Model')).not.toBeInTheDocument();
  });

  it('calls onRowClick when a card is clicked, but not from its checkbox or actions', async () => {
    const user = userEvent.setup();
    const onRowClick = vi.fn();
    render(<Harness onRowClick={onRowClick} />);

    const card = getCard('hr-policy-qa');
    await user.click(within(card).getByRole('checkbox'));
    await user.click(within(card).getByRole('button', { name: 'Actions for hr-policy-qa' }));

    expect(onRowClick).not.toHaveBeenCalled();

    await user.click(within(card).getByText('meta/llama-3.1-8b-instruct'));

    expect(onRowClick).toHaveBeenCalledWith(AGENTS[1], 1, expect.anything());
  });

  it('opens a card from the keyboard', async () => {
    const user = userEvent.setup();
    const onRowClick = vi.fn();
    render(<Harness onRowClick={onRowClick} />);

    getOpenRowButtons()[0].focus();
    await user.keyboard('{Enter}');

    expect(onRowClick).toHaveBeenCalledWith(AGENTS[0], 0, expect.anything());
  });

  it('renders one keyboard target per card', () => {
    render(<Harness onRowClick={vi.fn()} />);

    expect(getOpenRowButtons()).toHaveLength(AGENTS.length);
  });

  it('opens a card from the keyboard when the first column is not on the card', async () => {
    const user = userEvent.setup();
    const onRowClick = vi.fn();
    render(
      <Harness
        onRowClick={onRowClick}
        makeColumns={(helper, prebuilt) => [
          prebuilt.rowExpansionColumn<Agent>(),
          ...makeColumns(helper, prebuilt),
        ]}
      />
    );

    getOpenRowButtons()[1].focus();
    await user.keyboard('{Enter}');

    expect(onRowClick).toHaveBeenCalledWith(AGENTS[1], 1, expect.anything());
  });

  it('opens a renderCard card from the keyboard', async () => {
    const user = userEvent.setup();
    const onRowClick = vi.fn();
    render(
      <Harness
        cardView={false}
        onRowClick={onRowClick}
        renderCard={(row) => <article>Custom {row.original.name}</article>}
      />
    );

    getOpenRowButtons()[1].focus();
    await user.keyboard('{Enter}');

    expect(onRowClick).toHaveBeenCalledWith(AGENTS[1], 1, expect.anything());
  });

  it('keeps the selection when switching between views', async () => {
    const user = userEvent.setup();
    render(<Harness />);

    await user.click(within(getCard('sql-analyst')).getByRole('checkbox'));
    await user.click(screen.getByRole('radio', { name: 'Table view' }));

    const row = screen.getByRole('row', { name: /sql-analyst/ });
    expect(within(row).getByRole('checkbox')).toBeChecked();
  });

  it('renders renderCard in place of the standard card and still handles clicks', async () => {
    const user = userEvent.setup();
    const onRowClick = vi.fn();
    render(
      <Harness
        cardView={false}
        onRowClick={onRowClick}
        renderCard={(row) => <article>Custom {row.original.name}</article>}
      />
    );

    expect(screen.getByRole('radiogroup', { name: 'View' })).toBeInTheDocument();
    expect(screen.queryByTestId('studio-data-view-card')).not.toBeInTheDocument();

    await user.click(screen.getByText('Custom hr-policy-qa'));

    expect(onRowClick).toHaveBeenCalledWith(AGENTS[1], 1, expect.anything());
  });

  it('shows the empty state when there are no rows', () => {
    render(<Harness data={[]} />);

    expect(screen.getByText('No Entries Found')).toBeInTheDocument();
    expect(screen.queryByTestId('studio-data-view-card-grid')).not.toBeInTheDocument();
  });

  it.each([
    { name: 'the standard card', props: {} },
    {
      name: 'renderCard',
      props: {
        cardView: false,
        renderCard: (row) => <article>{row.original.name}</article>,
      } satisfies Partial<StudioDataViewProps>,
    },
  ])('leaves out the sub-rows of rows expanded in the table with $name', async ({ props }) => {
    const user = userEvent.setup();
    render(
      <Harness
        {...props}
        displayMode="table"
        data={NESTED_AGENTS}
        onRowClick={vi.fn()}
        makeColumns={(helper, prebuilt) => [
          prebuilt.rowExpansionColumn<Agent>(),
          ...makeColumns(helper, prebuilt),
        ]}
      />
    );

    await user.click(screen.getAllByRole('button', { name: 'Expand row' })[0]);
    expect(screen.getByText('hr-policy-qa-v2')).toBeInTheDocument();

    await user.click(screen.getByRole('radio', { name: 'Card view' }));

    expect(screen.getByText('hr-policy-qa')).toBeInTheDocument();
    expect(screen.queryByText('hr-policy-qa-v2')).not.toBeInTheDocument();
    expect(getOpenRowButtons()).toHaveLength(2);
  });

  describe('getRowHref', () => {
    const getRowHref = (agent: Agent) => `/agents/${agent.id}`;

    beforeEach(() => vi.mocked(prefetchRoute).mockClear());

    it("prefetches a card's page once per card the pointer enters", () => {
      render(<Harness onRowClick={vi.fn()} getRowHref={getRowHref} />);

      fireEvent.mouseOver(screen.getByText('sql-analyst'));
      fireEvent.mouseOver(screen.getByText('meta/llama-3.1-70b-instruct'));
      fireEvent.mouseOver(screen.getByText('hr-policy-qa'));

      expect(vi.mocked(prefetchRoute).mock.calls).toEqual([['/agents/a-1'], ['/agents/a-2']]);
    });

    it("prefetches a card's page when its keyboard target gets focus", () => {
      render(<Harness onRowClick={vi.fn()} getRowHref={getRowHref} />);

      getOpenRowButtons()[1].focus();

      expect(prefetchRoute).toHaveBeenCalledWith('/agents/a-2');
    });
  });
});
