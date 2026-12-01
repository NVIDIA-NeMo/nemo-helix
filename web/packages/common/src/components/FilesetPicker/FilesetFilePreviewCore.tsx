// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { DownloadFilesetFile } from '@nemo/common/src/api/filesets/filesetPages';
import { FilesetFilePreviewBody } from '@nemo/common/src/components/FilesetPicker/FilesetFilePreviewBody';
import { IconDocument } from '@nemo/icons/icons';
import { Flex, SidePanel } from '@nvidia/foundations-react-core';
import type { FC } from 'react';

export interface FilesetFilePreviewCoreProps {
  workspace: string;
  filesetName: string;
  /** The file to show. The panel is closed while this is null. */
  filePath: string | null;
  onClose: () => void;
  downloadFile: DownloadFilesetFile;
}

export const FilesetFilePreviewCore: FC<FilesetFilePreviewCoreProps> = ({
  workspace,
  filesetName,
  filePath,
  onClose,
  downloadFile,
}) => {
  if (filePath === null) {
    return null;
  }

  return (
    <SidePanel
      open
      side="right"
      modal
      bordered
      className="w-full max-w-[960px]"
      onOpenChange={(open) => {
        if (!open) {
          onClose();
        }
      }}
      slotHeading={
        <Flex align="center" gap="density-md" className="min-w-0">
          <IconDocument size="16" className="shrink-0" aria-hidden="true" />
          <span className="truncate">
            {workspace}/{filesetName}/{filePath}
          </span>
        </Flex>
      }
    >
      <FilesetFilePreviewBody
        workspace={workspace}
        filesetName={filesetName}
        filePath={filePath}
        downloadFile={downloadFile}
      />
    </SidePanel>
  );
};
