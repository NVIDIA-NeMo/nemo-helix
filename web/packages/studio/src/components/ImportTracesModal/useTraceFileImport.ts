// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useToast } from '@nemo/common/src/providers/toast/useToast';
import { getAgentsListExecuteJobsQueryKey } from '@nemo/sdk/generated/agents/agents';
import { useCompassGetAnalysisConfig } from '@nemo/sdk/generated/compass/compass-analysis-configs';
import { getListSpansQueryKey } from '@nemo/sdk/generated/platform/spans';
import { getListTracesQueryKey } from '@nemo/sdk/generated/platform/traces';
import {
  type InsightsTriggerResult,
  isQualifiedModelRef,
  triggerInsightsRuns,
} from '@studio/api/insightsAnalysis';
import { queryClient } from '@studio/api/queryClient';
import {
  DEFAULT_SPANS_SOURCE,
  ingestTraceFiles,
  namedAgentsOf,
  readTraceFile,
  type SelectedTraceFile,
} from '@studio/components/ImportTracesModal/ingestTraceFiles';
import { isLightningModel } from '@studio/components/ImportTracesModal/modelGuidance';
import type { ImportTraceResult } from '@studio/components/ImportTracesModal/types';
import { useEffect, useMemo, useRef, useState } from 'react';

/** Formats whose records carry no agent field, so an agent-scoped import cannot reattribute them. */
const UNATTRIBUTABLE_FORMATS = new Set(['chat-completions', 'otlp-protobuf']);

const SOURCE_PATTERN = /^[A-Za-z0-9][A-Za-z0-9_.-]*$/;

export const IMPORTING_LABEL = 'Importing...';

export interface UseTraceFileImportOptions {
  open: boolean;
  workspace: string;
  /**
   * Attribute every imported record to this agent, overriding whatever agent the file carries.
   * Leave unset to keep each file's own agent; insights analysis is then not offered.
   */
  agent?: string;
}

export interface TraceFileImportOutcome {
  agents: string[];
  succeeded: number;
  failed: number;
  insightsNeedsAttention: boolean;
  agentsListed: boolean;
}

export interface TraceFileImport {
  workspace: string;
  agent?: string;
  files: SelectedTraceFile[];
  namedAgents: string[];
  addFiles: (selected: File[]) => Promise<void>;
  removeFile: (id: string) => void;
  clearFiles: () => void;
  source: string;
  setSource: (source: string) => void;
  needsSource: boolean;
  invalidSource: boolean;
  unattributable: boolean;
  includesUnattributable: boolean;
  insightsAvailable: boolean;
  runInsights: boolean;
  setRunInsights: (run: boolean) => void;
  insightsOptions: string;
  setInsightsOptions: (value: string) => void;
  configFailed: boolean;
  defaultModel: string;
  setDefaultModel: (model: string) => void;
  fastModel: string;
  setFastModel: (model: string) => void;
  results: ImportTraceResult[] | null;
  insightsResults: InsightsTriggerResult[] | null;
  isImporting: boolean;
  canImport: boolean;
  runImport: (options?: { agent?: string }) => Promise<TraceFileImportOutcome | null>;
  reset: () => void;
}

export const useTraceFileImport = ({
  open,
  workspace,
  agent,
}: UseTraceFileImportOptions): TraceFileImport => {
  const [files, setFiles] = useState<SelectedTraceFile[]>([]);
  const [source, setSource] = useState(DEFAULT_SPANS_SOURCE);
  const [results, setResults] = useState<ImportTraceResult[] | null>(null);
  const [insightsResults, setInsightsResults] = useState<InsightsTriggerResult[] | null>(null);
  const [runInsights, setRunInsights] = useState(true);
  const [defaultModel, setDefaultModel] = useState('');
  const [fastModel, setFastModel] = useState('');
  const [insightsOptions, setInsightsOptions] = useState('');
  const [isImporting, setIsImporting] = useState(false);
  const importGeneration = useRef(0);
  const selectionGeneration = useRef(0);

  const toast = useToast();

  /**
   * Analysis is configured and queued per agent, so the trigger and the model pair it would use
   * only belong to an import pinned to one. A workspace-wide import names whichever agents its
   * files happen to carry, which is not a set the user picked — it offers ingest alone.
   */
  const insightsAvailable = !!agent;
  const willRunInsights = insightsAvailable && runInsights;

  const showModelWarning = willRunInsights && [defaultModel, fastModel].some(isLightningModel);

  useEffect(() => {
    if (open && showModelWarning) {
      setInsightsOptions('settings');
    }
  }, [open, showModelWarning]);

  const { data: analysisConfig, isError: configFailed } = useCompassGetAnalysisConfig(
    workspace,
    agent ?? '',
    { query: { enabled: willRunInsights, retry: false } }
  );

  /**
   * Seed the pickers with the stored pair so the modal shows what the run would use. Keyed on the
   * config's own identity, so re-selecting files for the same agent does not discard an edit — and
   * on `open`, because closing clears the pair while the cached config stays identical, which would
   * otherwise leave the pickers empty for the rest of the session.
   */
  useEffect(() => {
    setDefaultModel(analysisConfig?.default_model ?? '');
    setFastModel(analysisConfig?.fast_model ?? '');
  }, [open, analysisConfig?.id, analysisConfig?.default_model, analysisConfig?.fast_model]);

  const clearFiles = () => {
    selectionGeneration.current += 1;
    setFiles([]);
  };

  const reset = () => {
    importGeneration.current += 1;
    clearFiles();
    setInsightsOptions('');
    setSource(DEFAULT_SPANS_SOURCE);
    setResults(null);
    setInsightsResults(null);
    setDefaultModel('');
    setFastModel('');
    setIsImporting(false);
  };

  /** Selections accumulate, so a set spread across directories can be picked up in passes. */
  const addFiles = async (selected: File[]) => {
    if (selected.length === 0) {
      return;
    }

    const generation = selectionGeneration.current;
    const read = await Promise.all(selected.map(readTraceFile));
    if (generation !== selectionGeneration.current) {
      return;
    }
    setFiles((current) => {
      const known = new Set(current.map(({ id }) => id));
      return [...current, ...read.filter(({ id }) => !known.has(id))];
    });
    setResults(null);
    setInsightsResults(null);
  };

  const removeFile = (id: string) =>
    setFiles((current) => current.filter((file) => file.id !== id));

  const runImport = async (
    options: { agent?: string } = {}
  ): Promise<TraceFileImportOutcome | null> => {
    const generation = ++importGeneration.current;
    const superseded = () => generation !== importGeneration.current;
    setIsImporting(true);
    setInsightsResults(null);

    try {
      const { results: imported, agents } = await ingestTraceFiles(files, {
        workspace,
        agent: options.agent ?? agent,
        source: source.trim() || DEFAULT_SPANS_SOURCE,
      });

      const succeeded = imported.filter(({ status }) => status === 'success').length;
      const failed = imported.filter(({ status, detail }) => status === 'error' && !detail).length;
      if (succeeded > 0) {
        void queryClient.invalidateQueries({ queryKey: getListTracesQueryKey(workspace) });
        void queryClient.invalidateQueries({ queryKey: getListSpansQueryKey(workspace) });
        toast.success(`Imported ${succeeded} file${succeeded === 1 ? '' : 's'}.`);
      }
      if (failed > 0) {
        toast.error(`${failed} import${failed === 1 ? '' : 's'} failed.`);
      }
      if (superseded()) {
        return null;
      }
      setResults(imported);

      const importedLabels = new Set(
        imported.filter(({ status }) => status === 'success').map(({ label }) => label)
      );
      const agentsListed = files
        .filter(({ label }) => importedLabels.has(label))
        .every(({ detection }) => !UNATTRIBUTABLE_FORMATS.has(detection.format as string));

      let insightsNeedsAttention = false;
      if (willRunInsights && agents.length > 0) {
        const triggered = await triggerInsightsRuns(workspace, agents, {
          default_model: defaultModel,
          fast_model: fastModel,
        });
        if (superseded()) {
          return null;
        }
        setInsightsResults(triggered);

        const started = triggered.filter(({ status }) => status === 'started').length;
        if (started > 0) {
          void queryClient.invalidateQueries({
            queryKey: getAgentsListExecuteJobsQueryKey(workspace),
          });
          toast.success(`Queued ${started} insights analysis run${started === 1 ? '' : 's'}.`);
        }
        insightsNeedsAttention = started < triggered.length;
      }

      return { agents, succeeded, failed, insightsNeedsAttention, agentsListed };
    } finally {
      if (!superseded()) {
        setIsImporting(false);
      }
    }
  };

  const importable = files.filter(({ detection }) => detection.format !== null);
  const namedAgents = useMemo(
    () => [...new Set(files.flatMap(namedAgentsOf))].sort((a, b) => a.localeCompare(b)),
    [files]
  );
  const needsSource = importable.some(({ detection }) => detection.format === 'spans');
  const includesUnattributable = importable.some(({ detection }) =>
    UNATTRIBUTABLE_FORMATS.has(detection.format as string)
  );
  const unattributable = !!agent && includesUnattributable;
  const invalidSource = needsSource && !SOURCE_PATTERN.test(source.trim());

  /** A malformed override would only fail once the analysis run is already running. */
  const hasInvalidModelRef =
    willRunInsights &&
    [defaultModel, fastModel].some(
      (ref) => ref.trim().length > 0 && !isQualifiedModelRef(ref.trim())
    );

  return {
    workspace,
    agent,
    files,
    namedAgents,
    addFiles,
    removeFile,
    clearFiles,
    source,
    setSource,
    needsSource,
    invalidSource,
    unattributable,
    includesUnattributable,
    insightsAvailable,
    runInsights,
    setRunInsights,
    insightsOptions,
    setInsightsOptions,
    configFailed,
    defaultModel,
    setDefaultModel,
    fastModel,
    setFastModel,
    results,
    insightsResults,
    isImporting,
    canImport: importable.length > 0 && !isImporting && !hasInvalidModelRef && !invalidSource,
    runImport,
    reset,
  };
};
