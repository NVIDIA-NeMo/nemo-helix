// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { StudioDataView } from '@nemo/common/src/components/DataView/StudioDataView';
import { useStudioDataViewState } from '@nemo/common/src/hooks/useStudioDataViewState';
import { Button, Flex, Text, ToggleButton } from '@nvidia/foundations-react-core';
import {
  parseReplacements,
  REPLACEMENT_MAP_COLUMN,
} from '@studio/components/AnonymizerRecordView/parse';
import { RewriteFlagBadge } from '@studio/components/AnonymizerRecordView/RewriteFlagBadge';
import {
  compareRewriteMetric,
  formatScore,
  isRewriteMetricKey,
  matchesRewriteMetricFilters,
  readRewriteMetrics,
  REWRITE_METRIC_LABELS,
  type RewriteMetricFilters,
  type RewriteMetrics,
} from '@studio/components/AnonymizerRecordView/rewriteMetrics';
import type { DataFileRow } from '@studio/components/FileRowEditor/types';
import {
  RESULT_PREVIEW_ROWS,
  resolveTextColumn,
} from '@studio/routes/AnonymizerJobDetailRoute/util';
import {
  memo,
  useCallback,
  useMemo,
  useLayoutEffect,
  useRef,
  useState,
  type ComponentProps,
  type FC,
} from 'react';

interface ResultsPreviewTableProps {
  readonly rows: readonly DataFileRow[];
  readonly textColumn: string | undefined;
  readonly isRewrite?: boolean;
  readonly onRowClick: (visibleRows: readonly DataFileRow[], index: number) => void;
}

const cellText = (value: unknown): string =>
  typeof value === 'object' ? JSON.stringify(value) : String(value);

const describeRow = (row: DataFileRow, textColumn: string | undefined): string => {
  const value = row[resolveTextColumn(row, textColumn)];
  return value == null ? '' : cellText(value);
};

const replacementCount = (row: DataFileRow): number =>
  parseReplacements(row[REPLACEMENT_MAP_COLUMN]).length;

interface PreviewRow {
  readonly source: DataFileRow;
  readonly text: string;
  readonly count: number;
  readonly metrics: RewriteMetrics;
}

const NO_FILTERS: RewriteMetricFilters = { needsHumanReview: false, anyHighLeaked: false };

const SCORE_COLUMNS = ['utilityScore', 'leakageMass', 'weightedLeakageRate'] as const;
const FLAG_COLUMNS = ['anyHighLeaked', 'needsHumanReview'] as const;

const comparePreviewRows = (a: PreviewRow, b: PreviewRow, id: string, desc: boolean): number => {
  if (isRewriteMetricKey(id)) {
    return compareRewriteMetric(a.metrics, b.metrics, id, desc);
  }
  const order = id === 'count' ? a.count - b.count : a.text.localeCompare(b.text);
  return desc ? -order : order;
};

export const ResultsPreviewTable: FC<ResultsPreviewTableProps> = memo(
  ({ rows, textColumn, isRewrite = false, onRowClick }) => {
    const dataViewState = useStudioDataViewState({
      defaultPageSize: RESULT_PREVIEW_ROWS,
      columnPinning: {},
    });

    const previewRows = useMemo<PreviewRow[]>(
      () =>
        rows.map((source) => ({
          source,
          text: describeRow(source, textColumn),
          count: replacementCount(source),
          metrics: readRewriteMetrics(source),
        })),
      [rows, textColumn]
    );

    const { pageIndex, pageSize } = dataViewState.pagination.state;
    const sortingState = dataViewState.sorting.state;
    const [filters, setFilters] = useState<RewriteMetricFilters>(NO_FILTERS);
    const { resetPagination } = dataViewState;
    const toggleFilter = useCallback(
      (key: keyof RewriteMetricFilters, pressed: boolean) => {
        setFilters((prev) => ({ ...prev, [key]: pressed }));
        resetPagination();
      },
      [resetPagination]
    );

    const filteredRows = useMemo(() => {
      if (!isRewrite) {
        return previewRows;
      }
      return previewRows.filter((row) => matchesRewriteMetricFilters(row.metrics, filters));
    }, [previewRows, isRewrite, filters]);

    const sortedRows = useMemo(() => {
      const [sort] = sortingState;
      if (!sort) {
        return filteredRows;
      }
      return [...filteredRows].sort((a, b) => comparePreviewRows(a, b, sort.id, sort.desc));
    }, [filteredRows, sortingState]);

    const sortedRowsRef = useRef(sortedRows);
    useLayoutEffect(() => {
      sortedRowsRef.current = sortedRows;
    }, [sortedRows]);
    const selectRow = useCallback(
      (row: PreviewRow) => {
        const visibleRows = sortedRowsRef.current;
        onRowClick(
          visibleRows.map((visible) => visible.source),
          visibleRows.indexOf(row)
        );
      },
      [onRowClick]
    );

    const pageRows = useMemo(
      () => sortedRows.slice(pageIndex * pageSize, (pageIndex + 1) * pageSize),
      [sortedRows, pageIndex, pageSize]
    );

    const makeColumns = useCallback<
      ComponentProps<typeof StudioDataView<PreviewRow>>['makeColumns']
    >(
      (col) => [
        col.accessor('text', {
          header: 'Record',
          cell: ({ getValue }) => <Text kind="body/regular/sm">{getValue()}</Text>,
        }),
        col.accessor('count', {
          header: 'Count',
          size: 100,
          enableResizing: false,
          cell: ({ getValue }) => <Text kind="body/regular/sm">{getValue()}</Text>,
        }),
        ...(isRewrite
          ? [
              ...SCORE_COLUMNS.map((key) =>
                col.accessor((row) => row.metrics[key], {
                  id: key,
                  header: REWRITE_METRIC_LABELS[key],
                  size: 130,
                  enableSorting: true,
                  cell: ({ getValue }) => (
                    <Text kind="body/regular/sm">{formatScore(getValue())}</Text>
                  ),
                })
              ),
              ...FLAG_COLUMNS.map((key) =>
                col.accessor((row) => row.metrics[key], {
                  id: key,
                  header: REWRITE_METRIC_LABELS[key],
                  size: 130,
                  enableSorting: true,
                  cell: ({ getValue }) => <RewriteFlagBadge value={getValue()} />,
                })
              ),
            ]
          : []),
        col.display({
          id: 'details',
          header: '',
          size: 100,
          enableResizing: false,
          cell: ({ row }) => (
            <Button kind="tertiary" onClick={() => selectRow(row.original)}>
              Details
            </Button>
          ),
        }),
      ],
      [selectRow, isRewrite]
    );

    return (
      <div className="flex flex-col min-h-[400px] max-h-[640px]">
        <StudioDataView<PreviewRow>
          dataViewState={dataViewState}
          makeColumns={makeColumns}
          onRowClick={selectRow}
          toolbarSlotStart={
            isRewrite ? (
              <Flex gap="density-sm" wrap="wrap">
                <ToggleButton
                  pressed={filters.needsHumanReview}
                  onPressedChange={(pressed) => toggleFilter('needsHumanReview', pressed)}
                >
                  {REWRITE_METRIC_LABELS.needsHumanReview}
                </ToggleButton>
                <ToggleButton
                  pressed={filters.anyHighLeaked}
                  onPressedChange={(pressed) => toggleFilter('anyHighLeaked', pressed)}
                >
                  {REWRITE_METRIC_LABELS.anyHighLeaked}
                </ToggleButton>
              </Flex>
            ) : undefined
          }
          attributes={{ DataViewRoot: { data: pageRows, totalCount: sortedRows.length } }}
        />
      </div>
    );
  }
);

ResultsPreviewTable.displayName = 'ResultsPreviewTable';
