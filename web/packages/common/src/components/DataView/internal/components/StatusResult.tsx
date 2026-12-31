// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type React from 'react';

import {
  Button,
  Flex,
  StatusMessage,
  type StatusMessageProps,
} from '@nvidia/foundations-react-core';
import { Filter, IconError } from '@nemo/icons/icons';

import { useInnerDataViewContext } from '../state/context';

interface TableStatusState extends Pick<
  ReturnType<typeof useInnerDataViewContext>,
  'isDataViewEmptyState' | 'isDataViewErrorState' | 'table' | 'state'
> {}

export interface StatusResultProps extends Partial<StatusMessageProps> {
  /**
   * @remarks
   * If you need to render a custom error state, you can use this render function.
   *
   * @example
   * ```tsx
   * renderErrorState={({ isDataViewEmptyState, isDataViewErrorState, table, state }) => (
   *   <StatusResult
   *     slotHeading="Something went wrong"
   *     slotSubheading="There was an error loading the data. If the problem persists, please contact support."
   *     slotFooter={<Button onClick={() => table.resetColumnFilters(true)}>Reset Filters</Button>}
   *   />
   * )}
   * ```
   */
  renderErrorState?: (tableState: TableStatusState) => React.JSX.Element;
  /**
   * @remarks
   * If you need to render a custom empty state, you can use this render function.
   *
   * @example
   * ```tsx
   * renderEmptyState={({ hasFiltersApplied, hasSearchApplied }) => (
   *   <StatusResult
   *     slotHeading={hasFiltersApplied || hasSearchApplied ? "No results" : "No jobs created"}
   *     slotSubheading={hasFiltersApplied || hasSearchApplied ? "No results match your filters" : "Create a job to get started."}
   *   />
   * )}
   * ```
   */
  renderEmptyState?: (
    tableState: TableStatusState & {
      hasFiltersApplied: boolean;
      hasSearchApplied: boolean;
    }
  ) => React.JSX.Element;
}

export function StatusResult({ renderErrorState, renderEmptyState, ...props }: StatusResultProps) {
  const { isDataViewEmptyState, isDataViewErrorState, table, state } = useInnerDataViewContext();

  if (isDataViewErrorState) {
    if (renderErrorState) {
      return renderErrorState({
        isDataViewEmptyState,
        isDataViewErrorState,
        table,
        state,
      });
    }
    return (
      <Flex justify="center" className="p-density-md">
        <StatusMessage
          attributes={{
            StatusMessageMedia: {
              className: '!text-feedback-danger',
            },
          }}
          slotMedia={<IconError variant="fill" />}
          slotHeading="Something went wrong"
          slotSubheading="There was an error loading the data. If the problem persists, please contact support."
          slotFooter={
            <Button onClick={() => window.location.reload()} kind="secondary" size="small">
              Refresh
            </Button>
          }
          {...props}
        />
      </Flex>
    );
  }

  if (isDataViewEmptyState) {
    const tableState = table.getState();
    const hasFiltersApplied = tableState.columnFilters.length > 0;
    const hasSearchApplied = tableState.globalFilter !== '';
    const action =
      hasFiltersApplied || hasSearchApplied ? (
        <Button
          onClick={() => {
            if (hasFiltersApplied) {
              table.resetColumnFilters(true);
            }
            if (hasSearchApplied) {
              state.searchBar.set('');
            }
          }}
          kind="secondary"
          size="small"
        >
          Clear filters
        </Button>
      ) : undefined;

    return renderEmptyState ? (
      renderEmptyState({
        isDataViewEmptyState,
        isDataViewErrorState,
        table,
        state,
        hasFiltersApplied,
        hasSearchApplied,
      })
    ) : (
      <Flex justify="center" className="p-density-md">
        <StatusMessage
          slotMedia={<Filter variant="line" />}
          slotHeading="No results"
          slotSubheading={
            hasFiltersApplied || hasSearchApplied
              ? 'No results match your filters'
              : 'There are no results to display.'
          }
          slotFooter={action}
          {...props}
        />
      </Flex>
    );
  }

  return null;
}
