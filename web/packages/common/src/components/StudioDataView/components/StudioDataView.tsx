// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import * as DataView from '@nemo/common/src/components/DataView';
import { ColumnFilterPanel } from '@nemo/common/src/components/StudioDataView/components/ColumnFilterPanel';
import { FilterPanel } from '@nemo/common/src/components/StudioDataView/components/FilterPanel';
import '@nemo/common/src/components/StudioDataView/styles.css';
import { StudioDataViewCard } from '@nemo/common/src/components/StudioDataView/components/StudioDataViewCard';
import { StudioDataViewPagination } from '@nemo/common/src/components/StudioDataView/components/StudioDataViewPagination';
import { StudioDataViewRoot } from '@nemo/common/src/components/StudioDataView/components/StudioDataViewRoot';
import { StudioDataViewTableContent } from '@nemo/common/src/components/StudioDataView/components/StudioDataViewTableContent';
import { StudioDataViewToolbar } from '@nemo/common/src/components/StudioDataView/components/StudioDataViewToolbar';
import {
  type RowClickHandler,
  type RowHrefGetter,
  RowKeyboardTarget,
  useRowClick,
} from '@nemo/common/src/components/StudioDataView/hooks/useRowClick';
import { TableEmptyState } from '@nemo/common/src/components/TableEmptyState';
import { Flex, Block, Grid, Spinner, Stack } from '@nvidia/foundations-react-core';
import { type ComponentProps, type ReactNode, type RefObject, useMemo, useState } from 'react';

const PREBUILT_COLUMN_IDS = new Set(['row-selection', 'row-actions', 'row-expansion']);

/**
 * Upper bound on skeleton rows while loading. Each KUI `Skeleton` forces a style recalc on mount and
 * again on its `animationstart`, so a full page of skeletons in a wide table blocks the main thread
 * for seconds. A short skeleton reads the same as a full one.
 */
const MAX_LOADING_ROWS = 10;

const renderDefaultEmptyState = () => (
  <Block className="h-full">
    <TableEmptyState
      className="py-4"
      header="No Entries Found"
      emptyMessage="No entries available."
    />
  </Block>
);

const renderCardLoadingState = () => (
  <Flex justify="center" align="center" className="flex-1 min-h-[300px]">
    <Spinner aria-label="Loading contents" />
  </Flex>
);

export const ROW_SELECTION_COLUMN_SIZE = 50;
export const ROW_ACTIONS_COLUMN_SIZE = 50;

export interface StudioDataViewTab {
  value: string;
  label: ReactNode;
  total?: number;
}

/**
 * Implements a common DataView component for Studio.
 * Opinionated prop choices for DataView components for consistency across Studio.
 */
interface Props<DataType> {
  dataViewState: DataView.DataViewState;
  makeColumns: ComponentProps<typeof DataView.Root<DataType>>['makeColumns'];
  /**
   * Called when a row is clicked or activated via keyboard (Enter/Space).
   * When provided, rows become clickable with cursor-pointer styling and keyboard-navigable.
   * Clicks on interactive child elements (buttons, links, inputs, etc.) are excluded automatically.
   * Add `data-no-row-click` to any element to opt it out of row-click delegation.
   *
   * For a row that opens a page, use `useRowLinks` from
   * `@nemo/common/src/hooks/useRowNavigation` instead: it returns this handler and `getRowHref`, so
   * hovering the row prefetches the page.
   */
  onRowClick?: RowClickHandler<DataType>;
  /**
   * The in-app path each row opens. Hovering a row, or focusing it with the keyboard, starts loading
   * that page's code. It doesn't open the page, and it needs `onRowClick`, which makes rows
   * clickable. `useRowLinks` returns both.
   */
  getRowHref?: RowHrefGetter<DataType>;
  /**
   * Maximum number of text lines to show in each data cell before truncating
   * with an ellipsis. Prebuilt columns (row-selection, row-actions) are not affected.
   */
  maxTwoLines?: boolean;
  /**
   * The data field to search against. When provided, the search bar is rendered
   * in the toolbar. When omitted, no search bar is shown.
   */
  searchField?: string;
  /**
   * Render function for bulk actions shown in the toolbar when rows are selected.
   * Receives the selected rows' original data (unwrapped from TanStack Row objects).
   * When omitted, no bulk actions toolbar is rendered.
   */
  renderBulkActions?: (props: {
    selectedRows: DataType[];
    table: DataView.TanstackTable.Table<DataType>;
  }) => ReactNode;
  /**
   * Custom content rendered in place of DataView.TableContent + DataView.Pagination.
   * Use this to render a card grid or other non-table layout inside DataView.Root.
   * When omitted, the default table with pagination is rendered.
   */
  children?: ReactNode;
  /** Rendered at the leading end of the toolbar row, before the search bar. */
  toolbarSlotStart?: ReactNode;
  /**
   * Rendered at the trailing end of the toolbar row (after the search bar and filter toggle).
   * Useful for controls like a sort dropdown that belong visually in the toolbar.
   */
  toolbarSlotEnd?: ReactNode;
  tabs?: StudioDataViewTab[];
  cardView?: boolean;
  renderCard?: (row: DataView.TanstackTable.Row<DataType>) => ReactNode;
  /**
   * Ref attached to the scrollable container that wraps custom `children`.
   * Pass this to a virtualizer so it can observe the scroll position.
   */
  scrollContainerRef?: RefObject<HTMLDivElement | null>;
  attributes?: {
    DataViewRoot?: Omit<
      ComponentProps<typeof DataView.Root<DataType>>,
      'dataMode' | 'state' | 'makeColumns'
    >;
    DataViewTableContent?: ComponentProps<typeof StudioDataViewTableContent>;
    DataViewPagination?: ComponentProps<typeof DataView.Pagination>;
    DataViewSearchBar?: ComponentProps<typeof DataView.SearchBar>;
  };
}

export type { StudioDataViewToolbarProps } from '@nemo/common/src/components/StudioDataView/components/StudioDataViewToolbar';
export { StudioDataViewToolbar } from '@nemo/common/src/components/StudioDataView/components/StudioDataViewToolbar';

export const StudioDataView = <DataType,>({
  attributes,
  children,
  makeColumns,
  dataViewState,
  onRowClick,
  getRowHref,
  maxTwoLines = true,
  renderBulkActions,
  scrollContainerRef,
  searchField,
  toolbarSlotStart,
  toolbarSlotEnd,
  tabs,
  cardView,
  renderCard,
}: Props<DataType>) => {
  const [showFilters, setShowFilters] = useState(false);
  const dataViewTabs = useMemo<DataView.DataViewTab[] | undefined>(
    () => tabs?.map(({ value, label, total }) => ({ value, children: label, count: total })),
    [tabs]
  );
  const toggleFilters = useMemo(() => () => setShowFilters((prev) => !prev), []);
  const data = attributes?.DataViewRoot?.data ?? [];
  const totalCount = attributes?.DataViewRoot?.totalCount ?? data.length;
  const isEmpty = totalCount === 0;
  const {
    wrapColumns,
    onClick: rowClickHandler,
    onAuxClick: rowAuxClickHandler,
    onMouseOver: rowPrefetchHandler,
    onFocus: rowFocusHandler,
    className: rowClickClassName,
  } = useRowClick(onRowClick, data, getRowHref);

  const isLoading = attributes?.DataViewRoot?.requestStatus === 'loading';
  const hasCardView = Boolean(cardView || renderCard);
  const showCards = hasCardView && dataViewState.displayMode.state === 'card';
  const rootState = useMemo<DataView.DataViewState>(
    () =>
      hasCardView || dataViewState.displayMode.state === 'table'
        ? dataViewState
        : {
            ...dataViewState,
            displayMode: { ...dataViewState.displayMode, state: 'table' },
          },
    [dataViewState, hasCardView]
  );
  const renderEmptyState =
    attributes?.DataViewTableContent?.renderEmptyState ?? renderDefaultEmptyState;

  const effectiveMakeColumns: typeof makeColumns = useMemo(() => {
    const withRowClick = showCards ? makeColumns : wrapColumns(makeColumns);
    const withRowActionsGuard: typeof makeColumns = isLoading
      ? (helper, prebuilt) =>
          withRowClick(helper, prebuilt).map((col) =>
            col.id === 'row-actions' ? { ...col, cell: () => null } : col
          )
      : withRowClick;
    if (!maxTwoLines) {
      return withRowActionsGuard;
    }

    return (helper, prebuilt) => {
      const columns = withRowActionsGuard(helper, prebuilt);

      return columns.map((col) => {
        if (PREBUILT_COLUMN_IDS.has(col.id ?? '')) {
          return col;
        }

        const originalCell = col.cell;
        return {
          ...col,
          cell: (context: DataView.TanstackTable.CellContext<DataType, unknown>) => {
            const content =
              typeof originalCell === 'function'
                ? originalCell(context)
                : typeof originalCell === 'string'
                  ? originalCell
                  : context.renderValue();

            return (
              <div className="line-clamp-[2] [&_span]:whitespace-normal" data-testid="line-clamp">
                {content}
              </div>
            );
          },
        };
      });
    };
  }, [makeColumns, wrapColumns, maxTwoLines, isLoading, showCards]);

  return (
    <StudioDataViewRoot
      dataMode="manual"
      state={rootState}
      data={data}
      makeColumns={effectiveMakeColumns}
      loadingRows={Math.min(dataViewState.pagination.state.pageSize, MAX_LOADING_ROWS)}
      {...attributes?.DataViewRoot}
      className={`studio-data-view-root ${attributes?.DataViewRoot?.className ?? ''}`}
    >
      <Stack className="relative flex-1 min-h-0 min-w-0 overflow-y-hidden" gap="density-xl">
        {dataViewTabs && (
          <DataView.Tabs
            tabs={dataViewTabs}
            value={dataViewState.tab.state}
            kind="secondary"
            className="shrink-0"
          />
        )}
        <StudioDataViewToolbar<DataType>
          searchField={searchField}
          showFilters={showFilters}
          onToggleFilters={toggleFilters}
          renderBulkActions={renderBulkActions}
          searchBarProps={attributes?.DataViewSearchBar}
          slotStart={toolbarSlotStart}
          slotEnd={toolbarSlotEnd}
          showLayoutToggle={hasCardView}
        />
        <Flex className="min-h-0 h-full">
          {children ? (
            <Block ref={scrollContainerRef} className="flex-1 min-w-0 min-h-[300px] overflow-auto">
              {children}
            </Block>
          ) : (
            <div className="flex flex-col flex-1 min-w-0 min-h-0 bg-surface-raised border border-base rounded-lg overflow-hidden">
              <StudioDataViewTableContent
                stickyTableHeader={attributes?.DataViewTableContent?.stickyTableHeader ?? true}
                onClick={rowClickHandler}
                onAuxClick={rowAuxClickHandler}
                onMouseOver={rowPrefetchHandler}
                onFocus={rowFocusHandler}
                renderEmptyState={renderDefaultEmptyState}
                {...attributes?.DataViewTableContent}
                className={`studio-data-view-table flex-1 min-w-0 ${rowClickClassName} ${attributes?.DataViewTableContent?.className ?? ''}`}
              />
              {showCards && (
                <Stack
                  className="flex-1 min-h-0 overflow-auto"
                  data-testid="studio-data-view-card-scroll-container"
                >
                  <DataView.CustomContent<DataType>
                    renderLoadingState={renderCardLoadingState}
                    renderEmptyState={renderEmptyState}
                    renderErrorState={attributes?.DataViewTableContent?.renderErrorState}
                  >
                    {({ rows }) => (
                      <Grid
                        colMinWidth="min(100%, 280px)"
                        colBehavior="static"
                        gap="density-lg"
                        padding="density-lg"
                        data-testid="studio-data-view-card-grid"
                        onClick={rowClickHandler}
                        onAuxClick={rowAuxClickHandler}
                        onMouseOver={rowPrefetchHandler}
                        onFocus={rowFocusHandler}
                      >
                        {rows
                          .filter((row) => row.depth === 0)
                          .map((row) => (
                            <Grid
                              key={row.id}
                              data-card-index={row.index}
                              className={`relative min-w-0 rounded ${onRowClick ? 'cursor-pointer' : ''}`}
                            >
                              {onRowClick && (
                                <RowKeyboardTarget
                                  dataIndex={row.index}
                                  onActivate={(e) => onRowClick(row.original, row.index, e)}
                                />
                              )}
                              {renderCard ? renderCard(row) : <StudioDataViewCard row={row} />}
                            </Grid>
                          ))}
                      </Grid>
                    )}
                  </DataView.CustomContent>
                </Stack>
              )}
              <StudioDataViewPagination isEmpty={isEmpty} {...attributes?.DataViewPagination} />
            </div>
          )}
          <FilterPanel
            showFilters={showFilters}
            containerTestId="studio-dataview-filter-panel-container"
            panelTestId="studio-dataview-filter-panel"
          >
            <ColumnFilterPanel />
          </FilterPanel>
        </Flex>
      </Stack>
    </StudioDataViewRoot>
  );
};
