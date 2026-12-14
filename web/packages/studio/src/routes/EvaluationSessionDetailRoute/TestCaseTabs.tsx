// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getErrorMessage } from '@nemo/common/src/api/common/utils';
import { ErrorMessage } from '@nemo/common/src/components/ErrorMessage';
import { formatDurationMs } from '@nemo/common/src/utils/date';
import { Wrench } from '@nemo/icons/icons';
import type { Span } from '@nemo/sdk/generated/platform/schema';
import { useGetSpan } from '@nemo/sdk/generated/platform/spans';
import {
  Button,
  Flex,
  Stack,
  TabsContent,
  TabsList,
  TabsRoot,
  TabsTrigger,
  Text,
} from '@nvidia/foundations-react-core';
import { PayloadPending } from '@studio/components/IntakeDetail/IntakeComponents/PayloadPending';
import { SpanPayloadFormatToggle } from '@studio/components/IntakeDetail/IntakeComponents/SpanPayloadFormatToggle';
import { SpanPayloadView } from '@studio/components/IntakeDetail/IntakeComponents/SpanPayloadView';
import { useSpanPayloadFormat } from '@studio/components/IntakeDetail/IntakeComponents/useSpanPayloadFormat';
import { QUERY_PARAMETERS } from '@studio/routes/constants';
import {
  findReplyCandidates,
  findToolCallSpans,
} from '@studio/routes/EvaluationSessionDetailRoute/transcriptSpans';
import type { SessionTrajectory } from '@studio/util/intakeTelemetry';
import { type FC, type ReactNode, useCallback, useMemo, useState } from 'react';
import { useSearchParams } from 'react-router';

const spanDuration = (span: Span): string | undefined => {
  if (!span.ended_at) {
    return undefined;
  }
  return formatDurationMs(Date.parse(span.ended_at) - Date.parse(span.started_at));
};

interface AgentReplyProps {
  workspace: string;
  candidates: readonly Span[];
}

const AgentReply: FC<AgentReplyProps> = ({ workspace, candidates }) => {
  const [replySummary, ...ancestors] = candidates;
  const {
    data: replySpan,
    isLoading,
    error,
  } = useGetSpan(
    workspace,
    replySummary?.span_id ?? '',
    { session_id: replySummary?.session_id },
    { query: { enabled: Boolean(replySummary) } }
  );
  let replyError: string | undefined;
  if (error && !replySpan) {
    replyError = getErrorMessage(error);
  } else if (
    replySpan &&
    (replySpan.session_id !== replySummary?.session_id ||
      replySpan.trace_id !== replySummary?.trace_id ||
      replySpan.span_id !== replySummary?.span_id)
  ) {
    replyError = 'The reply does not belong to this session or trace.';
  }
  const outputFormat = useSpanPayloadFormat(replyError ? undefined : replySpan?.output);

  if (!isLoading && !replyError && replySpan && !replySpan.output?.trim() && ancestors.length > 0) {
    return <AgentReply workspace={workspace} candidates={ancestors} />;
  }

  return (
    <Stack gap="density-sm" className="min-w-0">
      <Flex justify="end">
        <SpanPayloadFormatToggle state={outputFormat} payloadLabel="reply" />
      </Flex>
      {isLoading ? <PayloadPending /> : null}
      {!isLoading && replyError ? (
        <ErrorMessage message={`The reply couldn't be loaded: ${replyError}`} />
      ) : null}
      {!isLoading && !replyError ? (
        <SpanPayloadView
          value={replySpan?.output}
          format={outputFormat.format}
          emptyMessage="No reply was recorded for this test."
        />
      ) : null}
    </Stack>
  );
};

const ToolCalls: FC<{
  toolSpans: readonly Span[];
  openSpan: (span: Span) => void;
  selectedSpanId: string | null;
}> = ({ toolSpans, openSpan, selectedSpanId }) => {
  return (
    <Stack
      gap="density-xs"
      className="rounded-sm border border-base bg-surface-raised p-density-lg"
      data-testid="test-case-tool-calls"
    >
      <Text kind="label/regular/md" className="text-secondary">
        Tool calls ({toolSpans.length})
      </Text>
      {toolSpans.length === 0 ? (
        <Text kind="body/regular/sm" className="text-secondary">
          No tool calls were recorded for this test.
        </Text>
      ) : (
        <Flex align="center" gap="density-sm" className="flex-wrap">
          {toolSpans.map((span) => (
            <Button
              key={span.span_id}
              kind={span.span_id === selectedSpanId ? 'primary' : 'secondary'}
              size="small"
              onClick={() => openSpan(span)}
            >
              <Wrench size="14" aria-hidden />
              {span.tool_name ?? span.name ?? 'tool'}
              {spanDuration(span) ? (
                <span className="text-secondary">{spanDuration(span)}</span>
              ) : null}
            </Button>
          ))}
        </Flex>
      )}
    </Stack>
  );
};

type TestCaseTab = 'reply' | 'trace';

/** The agent's reply, and the full trace with shortcuts to each tool call. */
export const TestCaseTabs: FC<{
  workspace: string;
  trajectories: readonly SessionTrajectory[];
  traceView: ReactNode;
}> = ({ workspace, trajectories, traceView }) => {
  const [searchParams, setSearchParams] = useSearchParams();
  const [tab, setTab] = useState<TestCaseTab>(() =>
    searchParams.has(QUERY_PARAMETERS.spanId) ? 'trace' : 'reply'
  );
  const spans = useMemo(
    () => trajectories.flatMap((trajectory) => trajectory.spans),
    [trajectories]
  );
  const replyCandidates = useMemo(() => findReplyCandidates(spans), [spans]);
  const toolSpans = useMemo(() => findToolCallSpans(spans), [spans]);

  const openSpan = useCallback(
    (span: Span) => {
      setSearchParams((previous) => {
        const next = new URLSearchParams(previous);
        if (span.trace_id) {
          next.set(QUERY_PARAMETERS.traceId, span.trace_id);
        }
        next.set(QUERY_PARAMETERS.spanId, span.span_id);
        return next;
      });
    },
    [setSearchParams]
  );

  return (
    <TabsRoot value={tab} onValueChange={(value) => setTab(value as TestCaseTab)}>
      <TabsList aria-label="Test case details">
        <TabsTrigger value="reply">Agent reply</TabsTrigger>
        <TabsTrigger value="trace">Trace</TabsTrigger>
      </TabsList>
      <TabsContent value="reply" className="items-stretch p-0 pt-density-lg">
        <AgentReply workspace={workspace} candidates={replyCandidates} />
      </TabsContent>
      <TabsContent value="trace" className="items-stretch p-0 pt-density-lg">
        <Stack gap="density-2xl" className="min-w-0">
          <ToolCalls
            toolSpans={toolSpans}
            openSpan={openSpan}
            selectedSpanId={searchParams.get(QUERY_PARAMETERS.spanId)}
          />
          {traceView}
        </Stack>
      </TabsContent>
    </TabsRoot>
  );
};
