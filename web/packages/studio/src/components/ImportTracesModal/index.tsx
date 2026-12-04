// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { LoadingButton } from '@nemo/common/src/components/LoadingButton';
import {
  Button,
  Flex,
  Modal,
  Stack,
  TabsContent,
  TabsList,
  TabsRoot,
  TabsTrigger,
  Text,
} from '@nvidia/foundations-react-core';
import { TraceFileImportPanel } from '@studio/components/ImportTracesModal/TraceFileImportPanel';
import { TraceImportSkillPrompt } from '@studio/components/ImportTracesModal/TraceImportSkillPrompt';
import type { ImportMethod } from '@studio/components/ImportTracesModal/types';
import {
  IMPORTING_LABEL,
  useTraceFileImport,
} from '@studio/components/ImportTracesModal/useTraceFileImport';
import { type FC, useState } from 'react';

export interface ImportTracesModalProps {
  open: boolean;
  onClose: () => void;
  workspace: string;
  /**
   * Attribute every imported record to this agent, overriding whatever agent the file
   * carries. Set when importing from an agent's own page; leave unset on the workspace-wide
   * Traces page to keep each file's own agent.
   */
  agent?: string;
}

/**
 * The two ways into Intake: hand the job to a coding agent running the `nemo-intake` skill —
 * which is what real trace volumes, formats, and live observability APIs need — or, for a small
 * set of files already on disk, upload them here directly.
 */
export const ImportTracesModal: FC<ImportTracesModalProps> = ({
  open,
  onClose,
  workspace,
  agent,
}) => {
  const [method, setMethod] = useState<ImportMethod>('skill');
  const traceImport = useTraceFileImport({ open, workspace, agent });
  const { isImporting, results } = traceImport;

  const resetAndClose = () => {
    setMethod('skill');
    traceImport.reset();
    onClose();
  };

  const handleClose = () => {
    if (isImporting) {
      return;
    }
    resetAndClose();
  };

  const handleImport = async () => {
    const outcome = await traceImport.runImport();
    if (outcome && outcome.failed === 0 && !outcome.insightsNeedsAttention) {
      resetAndClose();
    }
  };

  return (
    <Modal
      open={open}
      onOpenChange={handleClose}
      slotHeading={
        <Stack gap="1">
          <Text kind="title/sm">Import traces</Text>
          <Text kind="body/regular/sm" className="text-secondary">
            Bring existing agent telemetry into Intake so it can be queried, analyzed, and turned
            into datasets.
          </Text>
        </Stack>
      }
      className="w-[90vw] max-w-[720px]"
      attributes={{ ModalFooter: { className: 'justify-end' } }}
      slotFooter={
        <Flex gap="density-sm">
          <Button kind="tertiary" onClick={handleClose} disabled={isImporting}>
            {results || method === 'skill' ? 'Close' : 'Cancel'}
          </Button>
          {method === 'files' && (
            <LoadingButton
              color="brand"
              onClick={handleImport}
              disabled={!traceImport.canImport}
              loading={isImporting}
            >
              {isImporting ? IMPORTING_LABEL : 'Import'}
            </LoadingButton>
          )}
        </Flex>
      }
    >
      <Stack gap="density-2xl">
        <TabsRoot value={method} onValueChange={(value) => setMethod(value as ImportMethod)}>
          <TabsList aria-label="Ways to import traces">
            <TabsTrigger value="skill" disabled={isImporting}>
              Use a skill
            </TabsTrigger>
            <TabsTrigger value="files" disabled={isImporting}>
              Select files
            </TabsTrigger>
          </TabsList>

          <TabsContent value="skill" className="items-stretch p-0 pt-density-lg">
            <TraceImportSkillPrompt workspace={workspace} agent={agent} className="h-80" />
          </TabsContent>

          <TabsContent value="files" className="items-stretch p-0 pt-density-lg">
            <TraceFileImportPanel traceImport={traceImport} />
          </TabsContent>
        </TabsRoot>
      </Stack>
    </Modal>
  );
};
