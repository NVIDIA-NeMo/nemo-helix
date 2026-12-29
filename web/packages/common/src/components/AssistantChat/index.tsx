// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { AssistantRuntimeProvider } from '@assistant-ui/react';
import { AssistantChatThread } from '@nemo/common/src/components/AssistantChat/AssistantChatThread';
import { modelSupportsImageAttachments } from '@nemo/common/src/components/AssistantChat/messageUtils';
import type { AssistantChatProps } from '@nemo/common/src/components/AssistantChat/types';
import { useAssistantChatRuntime } from '@nemo/common/src/components/AssistantChat/useAssistantChatRuntime';
import { MODEL_TYPE_TRAITS } from '@nemo/common/src/utils/modelType';
import cn from 'classnames';
import { type FC, useMemo } from 'react';

export type { AssistantChatProps } from '@nemo/common/src/components/AssistantChat/types';
export { ComposerMode } from '@nemo/common/src/components/AssistantChat/types';

export const AssistantChat: FC<AssistantChatProps> = ({
  model,
  workspace,
  baseURL,
  modelType = 'chat',
  promptData,
  reasoning,
  tools,
  extraHeaders,
  assistantName,
  placeholder,
  disabled = false,
  showRunningIndicator,
  attributes,
  className,
  initialMessages = [],
  onError,
  describeError,
  onMessageComplete,
  onRunningChange,
  onEmptyChange,
  onReset,
  composerMode,
  broadcast,
  stopCount,
  slotComposerStart,
  emptyState,
  messageContentProps,
  toolCallPartComponent,
  composerOverride,
  enableImageAttachments = true,
}) => {
  // Gate image attachments on both the caller's opt-in and a naive model
  // capability check, so a text-only model never offers an image affordance.
  const imageAttachmentsEnabled =
    enableImageAttachments &&
    MODEL_TYPE_TRAITS[modelType].generatesText &&
    modelSupportsImageAttachments(model);

  const { handleReset, runtime } = useAssistantChatRuntime({
    model,
    workspace,
    baseURL,
    modelType,
    promptData,
    reasoning,
    tools,
    extraHeaders,
    disabled,
    initialMessages,
    onError,
    describeError,
    onMessageComplete,
    onRunningChange,
    onEmptyChange,
    onReset,
    broadcast,
    stopCount,
    enableImageAttachments: imageAttachmentsEnabled,
  });

  const composerPlaceholder = useMemo(
    () => placeholder || `Message ${assistantName || model || 'Your Assistant'}`,
    [assistantName, model, placeholder]
  );

  return (
    <AssistantRuntimeProvider runtime={runtime}>
      <div className={cn('h-full w-full', className)}>
        <AssistantChatThread
          disabled={disabled}
          placeholder={composerPlaceholder}
          onReset={handleReset}
          showRunningIndicator={showRunningIndicator}
          attributes={attributes}
          composerMode={composerMode}
          slotComposerStart={slotComposerStart}
          emptyState={emptyState}
          messageContentProps={messageContentProps}
          toolCallPartComponent={toolCallPartComponent}
          composerOverride={composerOverride}
          enableImageAttachments={imageAttachmentsEnabled}
        />
      </div>
    </AssistantRuntimeProvider>
  );
};
