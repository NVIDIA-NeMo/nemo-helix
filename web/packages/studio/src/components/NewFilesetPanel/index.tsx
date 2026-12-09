// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { StorageBackend } from '@nemo/common/src/utils/storageBackend';
import { FilesetPurpose } from '@nemo/sdk/generated/platform/schema/FilesetPurpose';
import { CreateFilesetPanel } from '@studio/components/CreateFilesetPanel';
import { PANEL_COPY, type PanelPurpose } from '@studio/components/CreateFilesetPanel/constants';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { FilesetDetailTab } from '@studio/routes/FilesetDetailRoute/constants';
import type { FC } from 'react';
import { useNavigate } from 'react-router';

// Not isRepositoryBackend: that only covers github/git, but HuggingFace, NGC and S3 filesets are external too.
const EXTERNAL_BACKENDS: ReadonlySet<StorageBackend | null | undefined> = new Set([
  'huggingface',
  'ngc',
  'github',
  's3',
]);

interface NewFilesetPanelProps {
  open: boolean;
  onClose: () => void;
  purpose?: PanelPurpose;
}

/**
 * The fileset creation panel for the current workspace. After creating, opens the fileset:
 * the Card tab for external-source filesets, the Files tab otherwise.
 */
export const NewFilesetPanel: FC<NewFilesetPanelProps> = ({
  open,
  onClose,
  purpose = FilesetPurpose.dataset,
}) => {
  const workspace = useWorkspaceFromPath();
  const navigate = useNavigate();

  return (
    <CreateFilesetPanel
      open={open}
      workspace={workspace}
      purpose={purpose}
      onClose={onClose}
      onCreated={(fileset) => {
        onClose();
        navigate(
          PANEL_COPY[purpose].getDetailRoute(fileset.workspace, fileset.name, {
            tab: EXTERNAL_BACKENDS.has(fileset.storage.type)
              ? FilesetDetailTab.Card
              : FilesetDetailTab.Files,
          })
        );
      }}
    />
  );
};
