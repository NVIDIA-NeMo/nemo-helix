// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { SampleRecordFormat } from '@nemo/common/src/utils/parseSampleRecords';
import {
  DEFAULT_MAX_FILE_SAMPLE_ROWS,
  type FileSampleMethod,
} from '@nemo/common/src/utils/sampleTextLines';
import type { FilesetFileOutput } from '@nemo/sdk/generated/platform/schema';
import { Flex, Select, Stack, Text } from '@nvidia/foundations-react-core';
import { FileSamplingMethodSelect } from '@studio/components/FileSamplingSnippet/FileSamplingMethodSelect';
import {
  FileSamplingSnippet,
  type FileSamplingDisplayMode,
} from '@studio/components/FileSamplingSnippet/FileSamplingSnippet';
import { useMemo, useState, type FC } from 'react';

const SAMPLE_ROW_CAP = 25;

const SUPPORTED_EXTENSIONS = new Set(['.csv', '.json', '.jsonl', '.parquet']);

const isSupportedDataFile = (path: string): boolean => {
  const lower = path.toLowerCase();
  return [...SUPPORTED_EXTENSIONS].some((ext) => lower.endsWith(ext));
};

interface SamplePreviewFormat {
  displayMode: FileSamplingDisplayMode;
  recordFormat?: SampleRecordFormat;
}

/**
 * Every supported data file previews as a table: JSONL as-is, Parquet because its rows arrive
 * as JSONL, and CSV / JSON parsed into records first. Anything else falls back to the code
 * editor so any text file is still readable.
 */
const getSamplePreviewFormat = (path: string): SamplePreviewFormat => {
  const lower = path.toLowerCase();
  if (lower.endsWith('.csv')) {
    return { displayMode: 'table', recordFormat: 'csv' };
  }
  if (lower.endsWith('.json')) {
    return { displayMode: 'table', recordFormat: 'json' };
  }
  if (lower.endsWith('.jsonl') || lower.endsWith('.parquet')) {
    return { displayMode: 'table' };
  }
  return { displayMode: 'code' };
};

export interface DatasetSamplePanelProps {
  workspace: string;
  filesetName: string;
  files: FilesetFileOutput[] | undefined;
}

/**
 * "Data sample" panel for the Dataset Card. Lets the user pick any file in the
 * fileset and preview a head / tail / random sample of its rows. CSV, JSON,
 * JSONL and Parquet files render as a table; other files fall back to the code
 * editor. Renders nothing when the fileset has no files at all.
 */
export const DatasetSamplePanel: FC<DatasetSamplePanelProps> = ({
  workspace,
  filesetName,
  files,
}) => {
  const availableFiles = useMemo(
    () => (files ?? []).slice().sort((a, b) => a.path.localeCompare(b.path)),
    [files]
  );

  const [selectedFilePath, setSelectedFilePath] = useState<string | undefined>(undefined);
  const [sampleMethod, setSampleMethod] = useState<FileSampleMethod>('head');
  const [maxRows, setMaxRows] = useState(DEFAULT_MAX_FILE_SAMPLE_ROWS);

  // Default to the first supported data file; fall back to first file if none
  // match, and re-validate whenever the file list changes (rename/delete).
  const activeFilePath = useMemo(() => {
    if (selectedFilePath && availableFiles.some((f) => f.path === selectedFilePath)) {
      return selectedFilePath;
    }
    return (availableFiles.find((f) => isSupportedDataFile(f.path)) ?? availableFiles[0])?.path;
  }, [selectedFilePath, availableFiles]);

  // Label options by full relative path, not just the basename: datasets often
  // repeat a filename across folders (train/data.jsonl, test/data.jsonl), and
  // identical labels make a selection look like a no-op even though it changed.
  const fileItems = useMemo(
    () => availableFiles.map((f) => ({ value: f.path, children: f.path })),
    [availableFiles]
  );

  if (!activeFilePath) {
    return null;
  }

  const { displayMode, recordFormat } = getSamplePreviewFormat(activeFilePath);

  return (
    <Stack
      gap="density-md"
      className="rounded-lg border border-base bg-surface-raised p-density-xl"
      data-testid="dataset-sample-panel"
    >
      <Flex justify="between" align="center" gap="density-md" wrap="wrap">
        <Text kind="title/sm">Data sample</Text>
        <Flex gap="density-md" align="center" wrap="wrap">
          <Select
            multiple={false}
            items={fileItems}
            value={activeFilePath}
            onValueChange={(next) => setSelectedFilePath(next as string)}
            className="w-[220px] grow-0"
            aria-label="Sample file"
          />
          <FileSamplingMethodSelect
            value={sampleMethod}
            onValueChange={setSampleMethod}
            rowCountGroup={{
              value: maxRows,
              onValueChange: setMaxRows,
              maxRows: SAMPLE_ROW_CAP,
            }}
          />
        </Flex>
      </Flex>

      <FileSamplingSnippet
        workspace={workspace}
        filesetName={filesetName}
        filePath={activeFilePath}
        maxSampleRows={maxRows}
        sampleMethod={sampleMethod}
        onSampledContentChange={NOOP_ON_SAMPLED_CONTENT_CHANGE}
        displayMode={displayMode}
        recordFormat={recordFormat}
      />
    </Stack>
  );
};

/** The panel only previews; it does not lift the sampled text to a parent. */
const NOOP_ON_SAMPLED_CONTENT_CHANGE = (): void => {};
