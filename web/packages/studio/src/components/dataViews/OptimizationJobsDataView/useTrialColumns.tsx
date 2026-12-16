// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { StudioDataView } from '@nemo/common/src/components/DataView/StudioDataView';
import { StatusBadge, type StatusConfigEntry } from '@nemo/common/src/components/StatusBadge';
import { EM_DASH } from '@nemo/common/src/constants';
import { formatDurationMs } from '@nemo/common/src/utils/date';
import { Cancel, CheckCircle, CloseCircle, Eye, Refresh } from '@nemo/icons/icons';
import { Badge, Button, Flex, Text } from '@nvidia/foundations-react-core';
import {
  formatParamValue,
  METRIC_SORT_PREFIX,
  PARAM_SORT_PREFIX,
  paramValue,
} from '@studio/components/dataViews/OptimizationJobsDataView/utils';
import type {
  Trial,
  TrialPhase,
} from '@studio/routes/agents/AgentOptimizationDetailRoute/studyResults';
import { type ComponentProps, useCallback } from 'react';

const formatMetric = (value: number | null): string => {
  if (value === null) {
    return EM_DASH;
  }
  const fixed = value.toLocaleString(undefined, { maximumFractionDigits: 4 });
  if (value !== 0 && Number(fixed.replace(/,/g, '')) === 0) {
    return value.toLocaleString(undefined, { maximumSignificantDigits: 4 });
  }
  return fixed;
};

/** `COMPLETE` → `Complete`, matching the sentence-case status text in the design. */
const formatState = (state: string): string =>
  state ? state.charAt(0) + state.slice(1).toLowerCase() : EM_DASH;

/**
 * Optuna's `TrialState` names, mapped onto the shared badge vocabulary.
 */
const TRIAL_STATUS_CONFIG: Record<string, StatusConfigEntry> = {
  COMPLETE: { label: 'Complete', color: 'green', icon: CheckCircle },
  FAIL: { label: 'Failed', color: 'red', icon: CloseCircle },
  PRUNED: { label: 'Pruned', color: 'yellow', icon: Cancel },
  RUNNING: { label: 'Running', color: 'blue', icon: Refresh },
  WAITING: { label: 'Waiting', color: 'gray', icon: Refresh },
};

const PHASE_LABELS: Record<TrialPhase, string> = {
  numeric: 'Parameter sweep',
  prompt: 'Prompt rewrite',
};

type MakeTrialColumns = NonNullable<ComponentProps<typeof StudioDataView<Trial>>['makeColumns']>;

interface UseTrialColumnsOptions {
  metricNames: string[];
  paramNames: string[];
  numericParams: ReadonlySet<string>;
  /** Parameters holding prose, such as prompts, previewed on one line with the full text a click away. */
  textParams: ReadonlySet<string>;
  showPhase: boolean;
  onDeploy?: (trial: Trial) => void;
  onViewParam: (trial: Trial, name: string) => void;
}

export const useTrialColumns = ({
  metricNames,
  paramNames,
  numericParams,
  textParams,
  showPhase,
  onDeploy,
  onViewParam,
}: UseTrialColumnsOptions): MakeTrialColumns =>
  useCallback<MakeTrialColumns>(
    ({ accessor, display }) => [
      accessor('number', {
        id: 'number',
        header: 'Trial',
        size: 110,
        enableSorting: true,
        cell: ({ row }) => <Text kind="body/semibold/md">Trial {row.original.number}</Text>,
      }),
      ...(showPhase
        ? [
            accessor('phase', {
              id: 'phase',
              header: 'Phase',
              size: 150,
              enableSorting: true,
              cell: ({ row }) => <Text>{PHASE_LABELS[row.original.phase]}</Text>,
            }),
          ]
        : []),
      ...metricNames.map((name) =>
        accessor(
          (row: Trial) => row.metrics.find((metric) => metric.name === name)?.value ?? null,
          {
            id: `${METRIC_SORT_PREFIX}${name}`,
            header: name,
            size: 140,
            enableSorting: true,
            cell: ({ row }) => (
              <Text className="tabular-nums">
                {formatMetric(
                  row.original.metrics.find((metric) => metric.name === name)?.value ?? null
                )}
              </Text>
            ),
          }
        )
      ),
      ...paramNames.map((name) =>
        accessor((row: Trial) => paramValue(row, name) ?? '', {
          id: `${PARAM_SORT_PREFIX}${name}`,
          header: name,
          size: textParams.has(name) ? 320 : 150,
          enableSorting: true,
          cell: ({ row }) => {
            const value = paramValue(row.original, name);
            if (value && textParams.has(name)) {
              return (
                <Flex align="center" gap="1" className="min-w-0">
                  <Text className="line-clamp-2 min-w-0">{value}</Text>
                  <Button
                    kind="tertiary"
                    size="small"
                    onClick={() => onViewParam(row.original, name)}
                    aria-label={`View ${name} for trial ${row.original.number}`}
                  >
                    <Eye />
                  </Button>
                </Flex>
              );
            }
            return (
              <Text className={`${numericParams.has(name) ? 'tabular-nums' : ''}`}>
                {value === undefined || value === '' ? EM_DASH : formatParamValue(value)}
              </Text>
            );
          },
        })
      ),
      accessor('durationSeconds', {
        id: 'duration',
        header: 'Duration',
        size: 120,
        enableSorting: true,
        cell: ({ row }) => (
          <Text className="tabular-nums">
            {row.original.durationSeconds === null
              ? EM_DASH
              : formatDurationMs(row.original.durationSeconds * 1_000)}
          </Text>
        ),
      }),
      accessor('state', {
        id: 'state',
        header: 'Status',
        size: 140,
        enableSorting: true,
        cell: ({ row }) =>
          row.original.state ? (
            <StatusBadge
              status={row.original.state}
              statusConfig={TRIAL_STATUS_CONFIG}
              fallback={{ label: formatState(row.original.state), color: 'gray' }}
            />
          ) : (
            <Text kind="body/regular/sm" className="text-placeholder">
              {EM_DASH}
            </Text>
          ),
      }),
      accessor('paretoOptimal', {
        id: 'frontier',
        header: 'Frontier',
        size: 130,
        enableSorting: true,
        cell: ({ row }) =>
          row.original.paretoOptimal ? (
            <Badge kind="outline" color="green">
              On frontier
            </Badge>
          ) : (
            <Text kind="body/regular/sm" className="text-placeholder">
              {EM_DASH}
            </Text>
          ),
      }),
      display({
        id: 'deploy',
        header: 'Deploy',
        size: 130,
        cell: ({ row }) => (
          <Button
            kind="secondary"
            size="small"
            disabled={!onDeploy || row.original.state !== 'COMPLETE'}
            onClick={() => onDeploy?.(row.original)}
            aria-label={`Deploy trial ${row.original.number}`}
          >
            Deploy
          </Button>
        ),
      }),
    ],
    [metricNames, paramNames, numericParams, textParams, showPhase, onDeploy, onViewParam]
  );
