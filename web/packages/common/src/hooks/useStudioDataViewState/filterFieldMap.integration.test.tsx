// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import * as DataView from '@nemo/common/src/components/DataView';
import { NumberRangeFilterControl } from '@nemo/common/src/components/StudioDataView/components/FilterPanel/NumberRangeFilter';
import { StudioDataViewRoot } from '@nemo/common/src/components/StudioDataView/components/StudioDataViewRoot';
import {
  numberRangeFilter,
  numberRangeFilterFn,
} from '@nemo/common/src/components/StudioDataView/utils/numberRangeFilter';
import {
  useStudioDataViewState,
  type UseStudioDataViewStateOptions,
} from '@nemo/common/src/hooks/useStudioDataViewState';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import type { ComponentProps, ReactNode } from 'react';
import { MemoryRouter } from 'react-router';

/**
 * Integration tests for the end-to-end range-filter path used by server-side (manual) data views:
 * a numeric column with a `numberRange` filter, rendered through the real `StudioDataViewRoot`, must
 * commit a `{ $gte, $lte }` value that then surfaces (remapped via `filterFieldMap`) in
 * `apiFilter.filter` — the object that keys the request.
 *
 * These exercise the real hooks/components (no mocks). Crucially the harness feeds **numeric** rows,
 * so without an explicit number-range filterFn TanStack would resolve the column to its built-in
 * `inNumberRange`, whose `autoRemove` drops the `{ $gte, $lte }` object and silently kills the
 * filter (the production bug this guards against).
 */

type MakeColumns<TRow> = ComponentProps<typeof StudioDataViewRoot<TRow>>['makeColumns'];
type FilterFieldMap = UseStudioDataViewStateOptions['filterFieldMap'];

interface HarnessValue {
  apiFilter: ReturnType<typeof useStudioDataViewState>['apiFilter'];
  table: ReturnType<typeof DataView.useInnerDataViewContext>['table'];
}

const renderDataView = <TRow,>({
  children,
  data,
  filterFieldMap,
  makeColumns,
}: {
  children?: ReactNode;
  data: TRow[];
  filterFieldMap: FilterFieldMap;
  makeColumns: MakeColumns<TRow>;
}): { current: HarnessValue } => {
  const result = {} as { current: HarnessValue };

  const Probe = ({ apiFilter }: Pick<HarnessValue, 'apiFilter'>) => {
    const { table } = DataView.useInnerDataViewContext();
    result.current = { apiFilter, table };
    return <div data-testid="api-filter">{JSON.stringify(apiFilter.filter ?? null)}</div>;
  };

  const Harness = () => {
    const state = useStudioDataViewState({ filterFieldMap });
    return (
      <StudioDataViewRoot
        data={data}
        dataMode="manual"
        makeColumns={makeColumns}
        state={state}
        totalCount={data.length}
      >
        <Probe apiFilter={state.apiFilter} />
        {children}
      </StudioDataViewRoot>
    );
  };

  render(<Harness />, { wrapper: MemoryRouter });
  return result;
};

interface Row {
  latency_ms?: { mean?: number };
}

// Numeric rows so TanStack's auto filterFn resolution would pick `inNumberRange` without the fix.
const DATA: Row[] = [
  { latency_ms: { mean: 5 } },
  { latency_ms: { mean: 150 } },
  { latency_ms: { mean: 500 } },
];

const makeLatencyColumns: MakeColumns<Row> = ({ accessor }) => [
  accessor((r) => r.latency_ms?.mean, {
    id: 'latency_ms',
    header: 'Avg Latency',
    meta: { filter: numberRangeFilter('Avg Latency') },
  }),
];

const LatencyFilterControl = () => {
  const { table } = DataView.useInnerDataViewContext();
  const column = table.getColumn('latency_ms');
  return column ? <NumberRangeFilterControl column={column as never} /> : null;
};

const renderLatencyView = (children?: ReactNode) =>
  renderDataView({
    children,
    data: DATA,
    filterFieldMap: { latency_ms: 'latency_ms.mean' },
    makeColumns: makeLatencyColumns,
  });

describe('useStudioDataViewState range-filter integration', () => {
  it('assigns the number-range filterFn so setFilterValue commits (not auto-removed)', async () => {
    const view = renderLatencyView();

    // Regression guard: the column must not fall through to TanStack's `inNumberRange`.
    expect(view.current.table.getColumn('latency_ms')?.getFilterFn()).toBe(numberRangeFilterFn);
    expect(view.current.apiFilter.filter).toBeUndefined();

    act(() => {
      view.current.table.getColumn('latency_ms')?.setFilterValue({ $gte: 5, $lte: undefined });
    });

    await waitFor(
      () =>
        expect(view.current.apiFilter.filter).toEqual({
          'latency_ms.mean': { $gte: 5 },
        }),
      { timeout: 2000 }
    );
  });

  it('emits both bounds under the dotted API key for a closed range', async () => {
    const view = renderLatencyView();

    act(() => {
      view.current.table.getColumn('latency_ms')?.setFilterValue({ $gte: 5, $lte: 250 });
    });

    await waitFor(
      () =>
        expect(view.current.apiFilter.filter).toEqual({
          'latency_ms.mean': { $gte: 5, $lte: 250 },
        }),
      { timeout: 2000 }
    );
  });

  it('drives apiFilter from the rendered range control (type + blur)', async () => {
    renderLatencyView(<LatencyFilterControl />);

    const min = screen.getByPlaceholderText('Min');
    fireEvent.change(min, { target: { value: '100' } });
    fireEvent.blur(min);

    await waitFor(
      () =>
        expect(screen.getByTestId('api-filter').textContent).toBe(
          JSON.stringify({ 'latency_ms.mean': { $gte: 100 } })
        ),
      { timeout: 2000 }
    );
  });
});

/** Evaluator columns use dynamic `evaluator-<name>` ids, so the view passes a function-form
 * `filterFieldMap` deriving `evaluators.<name>.mean`. Guards that path end-to-end. */
interface EvaluatorRow {
  aggregate_scores?: { [name: string]: { mean?: number } };
}

const EVALUATOR_DATA: EvaluatorRow[] = [
  { aggregate_scores: { accuracy: { mean: 0.2 } } },
  { aggregate_scores: { accuracy: { mean: 0.6 } } },
  { aggregate_scores: { accuracy: { mean: 0.95 } } },
];

// Mirrors ExperimentGroupDataView's getEvaluationFilterField for the dynamic evaluator id.
const evaluatorFilterField = (id: string): string | undefined => {
  const match = id.match(/^evaluator-(.+)$/);
  return match ? `evaluators.${match[1]}.mean` : undefined;
};

const makeEvaluatorColumns: MakeColumns<EvaluatorRow> = ({ accessor }) => [
  accessor((r) => r.aggregate_scores?.accuracy?.mean, {
    id: 'evaluator-accuracy',
    header: 'Avg Accuracy',
    meta: { filter: numberRangeFilter('Avg Accuracy') },
  }),
];

describe('useStudioDataViewState range-filter integration (function-form filterFieldMap)', () => {
  it('remaps a dynamic evaluator column id to its dotted API key', async () => {
    const view = renderDataView({
      data: EVALUATOR_DATA,
      filterFieldMap: evaluatorFilterField,
      makeColumns: makeEvaluatorColumns,
    });

    // Same regression guard as latency: the column must resolve to the number-range filterFn.
    expect(view.current.table.getColumn('evaluator-accuracy')?.getFilterFn()).toBe(
      numberRangeFilterFn
    );

    act(() => {
      view.current.table.getColumn('evaluator-accuracy')?.setFilterValue({ $gte: 0.5, $lte: 0.9 });
    });

    await waitFor(
      () =>
        expect(view.current.apiFilter.filter).toEqual({
          'evaluators.accuracy.mean': { $gte: 0.5, $lte: 0.9 },
        }),
      { timeout: 2000 }
    );
  });
});

/** run_count is a flat scalar metric (not a `.<stat>` rollup), so the view's filter-field function
 * returns undefined for it and the range filter must emit under the plain `run_count` key —
 * matching the backend's `filter[run_count][$gte]=5` shape. */
interface RunCountRow {
  run_count?: number;
}

const RUN_COUNT_DATA: RunCountRow[] = [{ run_count: 1 }, { run_count: 5 }, { run_count: 20 }];

const makeRunCountColumns: MakeColumns<RunCountRow> = ({ accessor }) => [
  accessor((r) => r.run_count, {
    id: 'run_count',
    header: 'Run Count',
    meta: { filter: numberRangeFilter('Run Count') },
  }),
];

describe('useStudioDataViewState range-filter integration (flat run_count key)', () => {
  it('emits a run_count range under its own flat key when the field function returns undefined', async () => {
    // Mirrors ExperimentGroupDataView: run_count isn't remapped, so the function returns undefined.
    const view = renderDataView({
      data: RUN_COUNT_DATA,
      filterFieldMap: () => undefined,
      makeColumns: makeRunCountColumns,
    });

    // Regression guard: numeric rows must still resolve to our filterFn, not `inNumberRange`.
    expect(view.current.table.getColumn('run_count')?.getFilterFn()).toBe(numberRangeFilterFn);

    act(() => {
      view.current.table.getColumn('run_count')?.setFilterValue({ $gte: 5, $lte: 20 });
    });

    await waitFor(
      () =>
        expect(view.current.apiFilter.filter).toEqual({
          run_count: { $gte: 5, $lte: 20 },
        }),
      { timeout: 2000 }
    );
  });
});
