// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { FileTag } from '@nemo/common/src/components/FileTag';
import { type RenderFileTagFn, FileUpload } from '@nemo/common/src/components/FileUpload';
import {
  AccordionContent,
  AccordionItem,
  AccordionRoot,
  AccordionTrigger,
  Checkbox,
  Flex,
  FormField,
  Stack,
  Text,
  TextInput,
} from '@nvidia/foundations-react-core';
import { FORMAT_LABELS } from '@studio/components/ImportTracesModal/detectTraceFormat';
import { ImportTracesResultList } from '@studio/components/ImportTracesModal/ImportTracesResultList';
import { DEFAULT_SPANS_SOURCE } from '@studio/components/ImportTracesModal/ingestTraceFiles';
import { InsightsModelPairFields } from '@studio/components/ImportTracesModal/InsightsModelPairFields';
import type { TraceFileImport } from '@studio/components/ImportTracesModal/useTraceFileImport';
import type { FC, ReactNode } from 'react';

const TRACE_FILE_ACCEPT = {
  'application/json': ['.json', '.jsonl'],
  'application/x-protobuf': ['.pb', '.binpb', '.protobuf'],
};

interface TraceFileImportPanelProps {
  traceImport: TraceFileImport;
  slotAction?: ReactNode;
  description?: ReactNode;
}

export const TraceFileImportPanel: FC<TraceFileImportPanelProps> = ({
  traceImport,
  slotAction,
  description,
}) => {
  const {
    workspace,
    agent,
    files,
    isImporting,
    source,
    invalidSource,
    runInsights,
    results,
    insightsResults,
  } = traceImport;

  const undetected = files.filter(({ detection }) => detection.format === null);
  const selectedByFile = new Map(files.map((selected) => [selected.file, selected]));

  const renderTraceFileTag: RenderFileTagFn = (file, disabled, onRemove) => {
    const selected = selectedByFile.get(file);
    if (!selected) {
      return null;
    }
    const { id, label, detection } = selected;
    return (
      <FileTag
        key={id}
        fileName={`${label} · ${detection.format ? FORMAT_LABELS[detection.format] : '?'}`}
        status={detection.format ? 'success' : 'error'}
        aria-label={`Remove ${label}`}
        disabled={disabled}
        onClick={onRemove}
      />
    );
  };

  return (
    <Stack gap="density-2xl">
      {description ?? (
        <Text className="text-secondary" kind="body/regular/sm">
          Each file is read as ATIF, direct spans, captured chat completions, or an OTLP protobuf,
          and sent to the matching Intake endpoint for workspace <strong>{workspace}</strong>.
          {agent ? (
            <>
              {' '}
              Records that carry an agent are attributed to <strong>{agent}</strong>, overriding the
              name in the file.
            </>
          ) : null}
        </Text>
      )}

      <Stack gap="density-md">
        <Flex align="end" gap="density-md">
          <Stack className="min-w-0 flex-1">
            <FileUpload
              label="Trace files"
              accept={TRACE_FILE_ACCEPT}
              files={files.length > 0 ? files.map(({ file }) => file) : undefined}
              disabled={isImporting}
              onDropAccepted={(accepted) => void traceImport.addFiles(accepted)}
              onRemoveFile={(file) => {
                const selected = selectedByFile.get(file);
                if (selected) {
                  traceImport.removeFile(selected.id);
                }
              }}
              renderFileTag={renderTraceFileTag}
              filesClassName="max-h-32 w-full overflow-y-auto"
            />
          </Stack>
          {slotAction}
        </Flex>
        {undetected.map(({ id, label, detection }) => (
          <Text key={id} kind="body/regular/xs" className="text-feedback-danger">
            {label}: {detection.format === null ? detection.message : ''}
          </Text>
        ))}
      </Stack>

      {traceImport.unattributable ? (
        <Text className="text-secondary" kind="body/regular/xs">
          Chat completions and OTLP protobufs carry no agent field that Studio can rewrite, so those
          records land in Intake but will not appear under <strong>{agent}</strong> unless their own
          spans already name it.
        </Text>
      ) : null}

      {traceImport.needsSource ? (
        <FormField
          slotLabel="Span source"
          status={invalidSource ? 'error' : undefined}
          slotError={
            invalidSource
              ? 'Use letters, digits, and . _ - only, starting with a letter or digit.'
              : undefined
          }
        >
          <TextInput
            value={source}
            onValueChange={traceImport.setSource}
            onKeyDown={(event) => {
              if (event.key === 'Enter') {
                event.preventDefault();
              }
            }}
            placeholder={DEFAULT_SPANS_SOURCE}
            aria-label="Span source"
          />
          <Text className="text-secondary" kind="body/regular/xs">
            Recorded on direct-span batches to name where they came from, such as{' '}
            <code>langsmith</code>. A file that names its own source keeps it.
          </Text>
        </FormField>
      ) : null}

      {traceImport.insightsAvailable ? (
        <Stack gap="density-md">
          <Stack gap="density-xs">
            <Checkbox
              checked={runInsights}
              onChange={(event) => traceImport.setRunInsights(event.target.checked)}
              slotLabel="Run insights analysis after import"
            />
            <Text className="text-secondary" kind="body/regular/xs">
              Queues a Compass run for <strong>{agent}</strong>, which must already be enabled with{' '}
              <code>nemo compass analysis enable</code>.
            </Text>
          </Stack>
          {runInsights ? (
            <AccordionRoot
              collapsible
              value={traceImport.insightsOptions}
              onValueChange={traceImport.setInsightsOptions}
            >
              <AccordionItem value="settings" className="border-b-0">
                <AccordionTrigger chevronPosition="start">Insights options</AccordionTrigger>
                <AccordionContent className="pt-density-md">
                  <InsightsModelPairFields
                    workspace={workspace}
                    agent={agent}
                    unresolved={traceImport.configFailed}
                    defaultModel={traceImport.defaultModel}
                    fastModel={traceImport.fastModel}
                    onDefaultModelChange={traceImport.setDefaultModel}
                    onFastModelChange={traceImport.setFastModel}
                  />
                </AccordionContent>
              </AccordionItem>
            </AccordionRoot>
          ) : null}
        </Stack>
      ) : null}

      {results ? (
        <ImportTracesResultList results={results} insightsResults={insightsResults} />
      ) : null}
    </Stack>
  );
};
