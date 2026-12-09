// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

// Source: Linear ASTD-896 'Create Dataset — Form Validation and Behavior' handoff; section numbers in
// comments refer to it.

import type { FilesetOutput } from '@nemo/sdk/generated/platform/schema';
import { FilesetPurpose } from '@nemo/sdk/generated/platform/schema/FilesetPurpose';
import {
  Button,
  SidePanel,
  TabsContent,
  TabsList,
  TabsRoot,
  TabsTrigger,
} from '@nvidia/foundations-react-core';
import { buildCreateRequest } from '@studio/components/CreateFilesetPanel/buildCreateRequest';
import {
  PANEL_COPY,
  type PanelPurpose,
  TAB_LABELS,
  TAB_ORDER,
  type TabId,
} from '@studio/components/CreateFilesetPanel/constants';
import {
  createInitialState,
  draftEntries,
  panelReducer,
} from '@studio/components/CreateFilesetPanel/draft';
import { getFilesetNameError } from '@studio/components/CreateFilesetPanel/filesetName';
import { parseSource } from '@studio/components/CreateFilesetPanel/parseSource';
import { SourceTabForm } from '@studio/components/CreateFilesetPanel/SourceTabForm';
import { UploadTabForm } from '@studio/components/CreateFilesetPanel/UploadTabForm';
import { useCreateFilesetFromDraft } from '@studio/components/CreateFilesetPanel/useCreateFilesetFromDraft';
import { useHuggingFaceDescription } from '@studio/components/CreateFilesetPanel/useHuggingFaceDescription';
import { useWorkspaceSecrets } from '@studio/components/CreateFilesetPanel/useWorkspaceSecrets';
import {
  buildRequestInput,
  hasErrors,
  validateDraft,
  visibleErrors,
} from '@studio/components/CreateFilesetPanel/validateDraft';
import { useFilesetNameStatus } from '@studio/components/filesets/hooks/useFilesetNameStatus';
import { HF_DEFAULT_ENDPOINT } from '@studio/util/storageConfigFromUrl';
import { useEffect, useReducer } from 'react';

export interface CreateFilesetPanelProps {
  open: boolean;
  workspace: string;
  onClose: () => void;
  onCreated: (fileset: FilesetOutput) => void;
  purpose?: PanelPurpose;
}

const isTabId = (value: string): value is TabId => TAB_ORDER.some((tab) => tab === value);

/** Side panel that creates a dataset or model fileset from an external source or uploaded files. */
export function CreateFilesetPanel({
  open,
  workspace,
  onClose,
  onCreated,
  purpose = FilesetPurpose.dataset,
}: CreateFilesetPanelProps) {
  const copy = PANEL_COPY[purpose];
  const [state, dispatch] = useReducer(panelReducer, undefined, createInitialState);
  const { tab, submitErrors, takenNames } = state;

  const hfDraft = state.drafts.huggingface;
  const hfParsed = parseSource('huggingface', hfDraft.source);
  // The card is read from the public hub, so it only describes a source on the default endpoint.
  const hfEndpoint = hfDraft.values.endpoint?.trim().replace(/\/+$/, '');
  const onDefaultHub = !hfEndpoint || hfEndpoint === HF_DEFAULT_ENDPOINT;
  const { data: hfDescription } = useHuggingFaceDescription(
    open &&
      onDefaultHub &&
      !hfDraft.descriptionTouched &&
      hfParsed.status === 'ok' &&
      'repo_id' in hfParsed.fields
      ? hfParsed.fields
      : undefined
  );
  // Until the user types a description, the card's is shown and submitted in its place.
  const storedDraft = state.drafts[tab];
  const draft =
    tab === 'huggingface' && hfDescription && !storedDraft.descriptionTouched
      ? { ...storedDraft, description: hfDescription }
      : storedDraft;

  const secrets = useWorkspaceSecrets(workspace, open);
  const { submit, isPending } = useCreateFilesetFromDraft(workspace, open, purpose);

  // Closing by any route (Cancel, the header X, the host) discards every tab's draft (spec 2).
  // Also runs on mount when the panel starts closed, resetting an already-initial state.
  useEffect(() => {
    if (!open) {
      dispatch({ type: 'reset' });
    }
  }, [open]);

  // The spec's own rules decide validity; the server is asked only about names that pass them.
  const formatError = getFilesetNameError(draft.name, {
    taken: false,
    workspace,
    noun: copy.noun,
  });
  const nameStatus = useFilesetNameStatus(workspace, formatError ? '' : draft.name);
  const nameTaken = nameStatus === 'conflict' || takenNames.includes(draft.name);

  const errors = validateDraft(tab, draft, {
    workspace,
    nameTaken,
    noun: copy.noun,
    // A failed lookup is not an empty workspace.
    noSecrets: !secrets.isLoading && !secrets.isError && secrets.names.length === 0,
  });
  const shownErrors = visibleErrors(errors, draft, submitErrors);

  const handleCreate = async () => {
    const input = hasErrors(errors) ? undefined : buildRequestInput(tab, draft);
    if (!input) {
      dispatch({ type: 'submit-rejected' });
      return;
    }

    const outcome = await submit(
      buildCreateRequest(input, purpose),
      tab === 'upload' ? draftEntries(draft) : undefined
    );
    if (outcome.status === 'conflict') {
      dispatch({ type: 'name-taken', name: draft.name });
    } else if (outcome.status === 'created') {
      onCreated(outcome.fileset);
      dispatch({ type: 'reset' });
      onClose();
    }
    // 'failed' was reported by toast, and a creation that finished after close was announced by
    // one; neither touches the panel, so a failure leaves the input to correct and retry.
  };

  return (
    <SidePanel
      slotHeading={copy.heading}
      side="right"
      open={open}
      onOpenChange={(next) => {
        if (!next) {
          onClose();
        }
      }}
      className="max-w-[600px] w-full"
      bordered
      modal
      // The draft is unsaved work, so a stray click outside must not discard it (spec 2).
      closeOnClickOutside={false}
      slotFooter={
        <>
          <Button type="button" kind="tertiary" onClick={onClose}>
            Cancel
          </Button>
          <Button
            type="button"
            color="brand"
            // A manually edited, invalid name disables Create; every other problem is reported on submit (spec 11.2).
            disabled={isPending || (draft.nameTouched && Boolean(errors.name))}
            onClick={handleCreate}
          >
            {isPending ? 'Creating…' : copy.submit}
          </Button>
        </>
      }
    >
      <TabsRoot
        className="w-full min-w-0"
        value={tab}
        onValueChange={(next) => {
          if (isTabId(next)) {
            dispatch({ type: 'tab-selected', tab: next });
          }
        }}
      >
        <TabsList>
          {TAB_ORDER.map((id) => (
            <TabsTrigger key={id} value={id}>
              {TAB_LABELS[id]}
            </TabsTrigger>
          ))}
        </TabsList>
        {/* Only the active tab renders: the other drafts live in the reducer. */}
        <TabsContent className="w-full min-w-0 p-0 items-stretch" value={tab}>
          {tab === 'upload' ? (
            <UploadTabForm
              draft={draft}
              errors={shownErrors}
              dispatch={dispatch}
              locked={isPending}
              noun={copy.noun.toLowerCase()}
            />
          ) : (
            <SourceTabForm
              key={tab}
              tab={tab}
              draft={draft}
              errors={shownErrors}
              secrets={secrets}
              dispatch={dispatch}
              urlPlaceholder={copy.urlPlaceholders[tab]}
            />
          )}
        </TabsContent>
      </TabsRoot>
    </SidePanel>
  );
}
