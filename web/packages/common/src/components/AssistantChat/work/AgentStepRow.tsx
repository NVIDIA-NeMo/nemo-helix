// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { TOOL_LABELS } from '@nemo/common/src/components/AssistantChat/toolCall/constants';
import {
  getSubtleToolIcon,
  resolveToolName,
} from '@nemo/common/src/components/AssistantChat/toolCall/helpers';
import type { AgentStep } from '@nemo/common/src/components/AssistantChat/types';
import { WORK_ICON_SIZE, WorkStep } from '@nemo/common/src/components/AssistantChat/work/WorkStep';
import { formatDurationMs } from '@nemo/common/src/utils/date';
import { Sparkle } from '@nemo/icons/icons';

interface AgentStepRowProps {
  readonly durationMs?: number;
  readonly errorType?: string;
  readonly failed?: boolean;
  readonly httpStatus?: number;
  readonly kind: AgentStep['kind'];
  readonly name: string;
  readonly running?: boolean;
}

const formatStepDuration = (ms: number): string =>
  formatDurationMs(ms < 1000 ? ms : Math.round(ms / 1000) * 1000);

const getErrorReason = (errorType?: string, httpStatus?: number): string | undefined =>
  [errorType, httpStatus && `HTTP ${httpStatus}`].filter(Boolean).join(', ') || undefined;

/** A streamed agent step names only its model or tool, so it shows as a row that never expands. */
export const AgentStepRow = ({
  durationMs,
  errorType,
  failed,
  httpStatus,
  kind,
  name,
  running,
}: AgentStepRowProps) => {
  const errorReason = getErrorReason(errorType, httpStatus);
  const toolName = resolveToolName(name);
  const Icon = kind === 'model' ? Sparkle : getSubtleToolIcon(toolName);
  const detail = <span className="text-subtle">{TOOL_LABELS[toolName] ?? name}</span>;
  const title =
    kind === 'model' ? (
      <>
        Model {detail} {running ? 'is thinking' : 'thought'}
      </>
    ) : (
      <>
        {running ? 'Using' : 'Used'} {detail}
      </>
    );

  return (
    <WorkStep
      data-testid="assistant-work-agent-step"
      disabled
      icon={<Icon size={WORK_ICON_SIZE} />}
      title={
        <>
          {title}
          {durationMs !== undefined && !running ? (
            <span className="text-subtle" data-testid="assistant-work-step-duration">
              {' · '}
              {formatStepDuration(durationMs)}
            </span>
          ) : null}
          {failed && !running ? (
            <span
              className="ml-density-xs text-feedback-danger"
              data-testid="assistant-work-step-failed"
            >
              Failed
              {errorReason ? ` (${errorReason})` : null}
            </span>
          ) : null}
        </>
      }
    />
  );
};
