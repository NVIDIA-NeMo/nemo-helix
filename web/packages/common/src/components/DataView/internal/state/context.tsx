// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

'use client';

import React from 'react';

import type { Row, Table } from '@tanstack/react-table';

import type { useDataViewState } from './useDataViewState';
import type { DataMode, IntentionalAny, QueryStatus } from '../types';

export interface DataViewContextStore {
  autoCellTooltips: boolean;
  data: unknown[];
  dataMode: DataMode;
  isDataViewEmptyState: boolean;
  isDataViewErrorState: boolean;
  isDataViewLoadingState: boolean;
  renderCustomRowExpansion: ((data: { row: Row<IntentionalAny> }) => React.JSX.Element) | undefined;
  requestStatus: QueryStatus | undefined;
  totalCount: number | undefined;
  state: ReturnType<typeof useDataViewState>;
  table: Table<IntentionalAny>;
}

const dataViewContext = React.createContext<DataViewContextStore>({} as never);

/**
 * @remarks A context to store data view state that is useful in data view sub-components. We prefer
 * passing props to sub-components directly when they're only used in one place, when when they're
 * used in multiple places it's convenient to just pass them in the root DataView component and
 * store them here.
 */
export function useInnerDataViewContext() {
  const context = React.useContext(dataViewContext);
  if (!context) {
    throw new Error('useInnerDataViewContext must be used within a DataView component');
  }
  return context;
}

export const DataViewContext = dataViewContext.Provider;
