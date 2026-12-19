// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useModelEntity } from '@nemo/common/src/api/models/useModelEntity';
import {
  WorkspaceModelSelect,
  type ModelSelection,
} from '@nemo/common/src/components/ModelSelectV2';
import {
  budgetBelowMaxTokens,
  capReasoningBudget,
  type ReasoningSetting,
} from '@nemo/common/src/components/ReasoningSelect';
import { getPartsFromReference } from '@nemo/common/src/namedEntity';
import { hasModelProvider, toInferenceModelName } from '@nemo/common/src/utils/models';
import { Collapse, Trash } from '@nemo/icons/icons';
import type { InferenceParams } from '@nemo/sdk/generated/platform/schema';
import { Flex, Stack, Text } from '@nvidia/foundations-react-core';
import {
  capMaxTokens,
  CHAT_INFERENCE_PARAM_FIELDS,
  chatMaxTokensLimit,
  chatParamMetadataForModel,
  DEFAULT_CHAT_INFERENCE_PARAMS,
  mergeChatParams,
} from '@studio/components/chat/params';
import { ModelChat } from '@studio/components/ModelChat';
import { useModelChatAvailability } from '@studio/hooks/useModelChatAvailability';
import {
  PANEL_ROLE_DOT_CLASS,
  type PanelChatControls,
  type PanelState,
} from '@studio/routes/ModelCompareRoute/types';
import { useCallback, useMemo, useState, type FC } from 'react';

interface ModelChatPanelProps extends PanelChatControls {
  panel: PanelState;
  /** Fallback workspace used only if a panel has no model assigned yet. */
  fallbackWorkspace: string;
  onToggle: (id: number) => void;
  onRemove: (id: number) => void;
  /** Receives the full URN ("workspace/name"), or null when cleared. */
  onModelChange: (id: number, modelURN: string | null, adapter?: string | null) => void;
  /** Hide the trash button (locked baseline in agent overlay, or only one panel). */
  hideRemove?: boolean;
}

export const ModelChatPanel: FC<ModelChatPanelProps> = ({
  panel,
  fallbackWorkspace,
  onToggle,
  onRemove,
  onModelChange,
  hideRemove,
  composerMode,
  broadcast,
  stopCount,
  onRunningChange,
  onEmptyChange,
  slotComposerEnd,
  composerSeed,
  seedQuestions,
}) => {
  const selectedModel: ModelSelection | null = panel.modelURN
    ? { model: panel.modelURN, adapter: panel.adapter ?? undefined }
    : null;
  const [inferenceParams, setInferenceParams] = useState<InferenceParams>(() => {
    // The chat runtime only reads max_tokens, so fold a saved completion-token limit into it.
    const { max_completion_tokens, ...saved } = panel.promptData?.inference_params ?? {};
    return mergeChatParams(DEFAULT_CHAT_INFERENCE_PARAMS, {
      ...saved,
      max_tokens: max_completion_tokens ?? saved.max_tokens,
    });
  });

  const modelKey = `${panel.modelURN ?? 'none'}:${panel.adapter ?? ''}`;
  const [reasoningChoice, setReasoningChoice] = useState<{
    modelKey: string;
    setting?: ReasoningSetting;
  }>({ modelKey });
  const reasoning = reasoningChoice.modelKey === modelKey ? reasoningChoice.setting : undefined;

  const handleModelChange = useCallback(
    (selection: ModelSelection) => {
      onModelChange(panel.id, selection.model, selection.adapter ?? null);
    },
    [panel.id, onModelChange]
  );

  // Derive display label + inference identity from the URN so the chat path
  // uses the model's actual workspace, not a route fallback.
  const parts = panel.modelURN ? getPartsFromReference(panel.modelURN) : null;
  const modelName = parts?.name ?? null;
  const modelWorkspace = parts?.workspace || fallbackWorkspace;

  const modelEntity = useModelEntity(panel.modelURN);
  const maxTokensLimit = chatMaxTokensLimit(modelEntity?.metadata?.max_output_tokens);
  const paramMetadata = useMemo(() => chatParamMetadataForModel(maxTokensLimit), [maxTokensLimit]);
  const cappedParams = useMemo(
    () => capMaxTokens(inferenceParams, maxTokensLimit),
    [inferenceParams, maxTokensLimit]
  );
  const maxTokens = cappedParams.max_tokens ?? paramMetadata.max_tokens.default;
  const reasoningControls = useMemo(
    () => budgetBelowMaxTokens(modelEntity?.metadata?.reasoning, maxTokens),
    [modelEntity?.metadata?.reasoning, maxTokens]
  );
  const sentReasoning = useMemo(
    () => capReasoningBudget(reasoning, maxTokens),
    [reasoning, maxTokens]
  );
  const adapter = useMemo(
    () =>
      panel.adapter ? modelEntity?.adapters?.find((a) => a.name === panel.adapter) : undefined,
    [modelEntity, panel.adapter]
  );

  const {
    modelChatStatus,
    unavailableReason,
    isLoading: isChatStatusLoading,
    isAdapterUnserved,
  } = useModelChatAvailability(modelEntity, { adapter });

  // The panel knows its adapter by name from URL state; the Adapter itself only
  // arrives with the model entity, and may never (a stale name from a link, an
  // adapter since deleted).
  const isAdapterEntityPending = Boolean(panel.adapter) && !modelEntity;
  const isLoadingChat = isChatStatusLoading || isAdapterEntityPending;

  // An adapter goes on the wire as `base&adapters/{ws}/{name}`, which the gateway
  // resolves through the base model's VirtualModel — so it needs no special base URL
  // and inherits that VM's middleware. Without a resolved Adapter there is no
  // composite to build, and falling back to the base name would quietly chat with
  // the wrong weights under an adapter's label.
  const adapterModelName =
    adapter && modelEntity ? toInferenceModelName(modelEntity, adapter) : undefined;
  const chatModelName = panel.adapter ? adapterModelName : modelName;
  const adapterUnresolved = Boolean(panel.adapter) && (!adapterModelName || isAdapterUnserved);

  if (panel.collapsed) {
    return (
      <button
        onClick={() => onToggle(panel.id)}
        className="flex h-full shrink-0 cursor-pointer flex-col items-center gap-3 rounded-lg border border-base bg-surface-raised px-2 py-4 hover:bg-surface-sunken"
        aria-label={`Expand ${panel.roleLabel}`}
      >
        <span className={`mt-1 h-2 w-2 rounded-full ${PANEL_ROLE_DOT_CLASS[panel.roleColor]}`} />
        <span className="text-sm font-medium [writing-mode:vertical-rl]">{panel.roleLabel}</span>
      </button>
    );
  }

  return (
    <div
      data-model-panel
      className="relative flex h-full min-w-[360px] flex-1 flex-col rounded-lg border border-base bg-surface-raised"
    >
      {/* Role label + panel actions — only in compare mode (multiple panels). */}
      {!panel.isSinglePanel && (
        <div className="flex shrink-0 items-center gap-2 border-b border-base px-3 py-2">
          <span className={`h-2 w-2 rounded-full ${PANEL_ROLE_DOT_CLASS[panel.roleColor]}`} />
          <Text kind="label/bold/md">{panel.roleLabel}</Text>
          <div className="ml-auto flex items-center gap-1">
            <button
              onClick={() => onToggle(panel.id)}
              className="text-fg-subdued hover:text-fg-base cursor-pointer rounded p-1.5 hover:bg-surface-sunken"
              aria-label={`Collapse ${panel.roleLabel}`}
            >
              <Collapse size="16" />
            </button>
            {!hideRemove && (
              <button
                onClick={() => onRemove(panel.id)}
                className="text-fg-subdued hover:text-fg-base cursor-pointer rounded p-1.5 hover:bg-surface-sunken"
                aria-label={`Remove ${panel.roleLabel}`}
              >
                <Trash size="16" />
              </button>
            )}
          </div>
        </div>
      )}
      {/* Model picker + inference params — shared across single and compare modes. */}
      <Flex className="shrink-0 items-center gap-2 border-b border-base px-3 py-2">
        <WorkspaceModelSelect
          workspace={modelWorkspace}
          include={hasModelProvider}
          value={selectedModel}
          onValueChange={handleModelChange}
          fullWidth
          disabled={panel.locked}
          showParams
          paramsIconOnly
          // A locked panel pins the model, not its sampling settings.
          paramsDisabled={false}
          paramsFields={CHAT_INFERENCE_PARAM_FIELDS}
          paramsFieldMetadata={paramMetadata}
          inferenceParams={cappedParams}
          onInferenceParamsChange={(next) =>
            setInferenceParams((prev) => mergeChatParams(prev, next))
          }
          paramsReasoning={{
            controls: reasoningControls,
            value: sentReasoning,
            onChange: (setting) => setReasoningChoice({ modelKey, setting }),
          }}
        />
      </Flex>

      {/* Chat surface */}
      <Stack className="min-h-0 flex-1 px-3 pb-1">
        <ModelChat
          // Remount (clears messages + metrics) when the selected model changes.
          key={modelKey}
          model={chatModelName ?? ''}
          workspace={modelWorkspace}
          disabled={!modelName || isLoadingChat || adapterUnresolved || undefined}
          modelChatStatus={modelChatStatus}
          unavailableReason={unavailableReason}
          deployModelRef={modelName ? `${modelWorkspace}/${modelName}` : undefined}
          deployModelLabel={panel.adapter ? 'Deploy base model' : undefined}
          emptyState={
            !modelName
              ? { slotHeading: 'Select a model to start chatting' }
              : adapterUnresolved && !isLoadingChat
                ? {
                    slotHeading: 'Adapter is not currently served',
                    slotSubheading:
                      'No provider lists this adapter among its served models, so it cannot be chatted with yet. It becomes available once the deployment serving its base model has loaded the adapter.',
                  }
                : undefined
          }
          promptData={{ ...panel.promptData, inference_params: cappedParams }}
          reasoning={sentReasoning}
          composerMode={composerMode}
          slotComposerEnd={slotComposerEnd}
          composerSeed={composerSeed}
          seedQuestions={seedQuestions}
          broadcast={broadcast}
          stopCount={stopCount}
          onRunningChange={
            onRunningChange ? (running) => onRunningChange(panel.id, running) : undefined
          }
          onEmptyChange={onEmptyChange ? (empty) => onEmptyChange(panel.id, empty) : undefined}
        />
      </Stack>
    </div>
  );
};
