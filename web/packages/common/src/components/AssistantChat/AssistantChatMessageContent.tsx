// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { MessagePrimitive, useAuiState } from '@assistant-ui/react';
import { ChatErrorBanner } from '@nemo/common/src/components/AssistantChat/ChatErrorBanner';
import { StoppedEarlyBanner } from '@nemo/common/src/components/AssistantChat/StoppedEarlyBanner';
import type { MessageRenderProps } from '@nemo/common/src/components/AssistantChat/types';
import { useIsFailedReplyExplanationPart } from '@nemo/common/src/components/AssistantChat/useMessageError';
import { AgentStepRow } from '@nemo/common/src/components/AssistantChat/work/AgentStepRow';
import { SubagentGroup } from '@nemo/common/src/components/AssistantChat/work/SubagentGroup';
import { ThoughtStep } from '@nemo/common/src/components/AssistantChat/work/ThoughtStep';
import { ToolCallStep } from '@nemo/common/src/components/AssistantChat/work/ToolCallStep';
import { WorkGroup } from '@nemo/common/src/components/AssistantChat/work/WorkGroup';
import {
  getStepArtifact,
  getSubagentGroupName,
  groupWorkParts,
  isSubagentGroupKey,
  WORK_GROUP_KEY,
} from '@nemo/common/src/components/AssistantChat/work/workParts';
import { MessageContent } from '@nemo/common/src/components/Chat/MessageContent';
import { Attachment } from '@nvidia/foundations-react-core';
import { type ReactNode, useCallback, useState } from 'react';

interface AssistantChatMessageContentProps extends MessageRenderProps {
  contentSurfaceClassName?: string;
}

const ContentSurface = ({
  children,
  className,
}: {
  children: ReactNode;
  className: string | undefined;
}) => {
  if (!className) {
    return children;
  }
  return (
    <div className={className} data-testid="assistant-chat-message-surface">
      {children}
    </div>
  );
};

const TextPart = ({
  contentSurfaceClassName,
  messageContentProps,
  text,
}: Pick<AssistantChatMessageContentProps, 'contentSurfaceClassName' | 'messageContentProps'> & {
  text: string;
}) => {
  const isFailureExplanation = useIsFailedReplyExplanationPart();
  if (!text.trim() || isFailureExplanation) {
    return null;
  }
  return (
    <ContentSurface className={contentSurfaceClassName}>
      <MessageContent content={text} {...messageContentProps} />
    </ContentSurface>
  );
};

/**
 * An image the user attached shows as a KUI media `Attachment`. An image the model generated is
 * the reply itself, so it keeps its full-size preview.
 */
const ImagePart = ({ image, filename }: { image: string; filename?: string }) => {
  const isUserMessage = useAuiState((state) => state.message.role === 'user');
  const name = filename ?? 'Attached image';
  if (isUserMessage) {
    return (
      <Attachment
        kind="media"
        className="mt-density-xs"
        slotMedia={<img src={image} alt="" />}
        data-testid="assistant-chat-message-image"
      >
        {name}
      </Attachment>
    );
  }
  return (
    <img
      src={image}
      alt={name}
      className="mt-density-xs max-h-64 w-auto rounded-lg border border-base object-contain"
    />
  );
};

export const AssistantChatMessageContent = ({
  contentSurfaceClassName,
  messageContentProps,
  toolCallPartComponent: ToolCallPart,
}: AssistantChatMessageContentProps) => {
  // GroupedParts keys groups by position, so reshaping parts on completion remounts them.
  const [workGroupUserOpen, setWorkGroupUserOpen] = useState<ReadonlyMap<number, boolean>>(
    () => new Map()
  );
  const handleWorkGroupUserOpenChange = useCallback((ordinal: number, open: boolean) => {
    setWorkGroupUserOpen((previous) => new Map(previous).set(ordinal, open));
  }, []);

  return (
    <>
      <MessagePrimitive.GroupedParts groupBy={groupWorkParts}>
        {({ part, children }) => {
          if ('indices' in part && isSubagentGroupKey(part.type)) {
            return (
              <SubagentGroup agent={getSubagentGroupName(part.type)} indices={part.indices}>
                {children}
              </SubagentGroup>
            );
          }
          switch (part.type) {
            case WORK_GROUP_KEY:
              return (
                <WorkGroup
                  indices={part.indices}
                  onUserOpenChange={handleWorkGroupUserOpenChange}
                  userOpenByOrdinal={workGroupUserOpen}
                >
                  {children}
                </WorkGroup>
              );
            case 'text':
              return (
                <TextPart
                  contentSurfaceClassName={contentSurfaceClassName}
                  messageContentProps={messageContentProps}
                  text={part.text}
                />
              );
            case 'image':
              return (
                <ContentSurface className={contentSurfaceClassName}>
                  <ImagePart image={part.image} filename={part.filename} />
                </ContentSurface>
              );
            case 'reasoning':
              return <ThoughtStep text={part.text} />;
            case 'tool-call': {
              const { durationMs, errorType, httpStatus, stepKind } = getStepArtifact(
                part.artifact
              );
              if (stepKind) {
                return (
                  <AgentStepRow
                    durationMs={durationMs}
                    errorType={errorType}
                    httpStatus={httpStatus}
                    failed={part.isError}
                    kind={stepKind}
                    name={part.toolName}
                    running={part.status.type === 'running'}
                  />
                );
              }
              if (ToolCallPart) {
                return <ToolCallPart {...part} />;
              }
              return (
                <ToolCallStep
                  args={part.args}
                  argsText={part.argsText}
                  isError={part.isError}
                  result={part.result}
                  running={part.status.type === 'running'}
                  toolName={part.toolName}
                />
              );
            }
            default:
              return null;
          }
        }}
      </MessagePrimitive.GroupedParts>
      <MessagePrimitive.Error>
        <ChatErrorBanner />
      </MessagePrimitive.Error>
      <StoppedEarlyBanner />
    </>
  );
};
