// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { DeleteConfirmationModal } from '@nemo/common/src/components/DeleteConfirmationModal';
import { QuickActionsMenuRoot } from '@nemo/common/src/components/QuickActionsMenu/QuickActionsMenuRoot';
import { logger } from '@nemo/common/src/utils/logger';
import { useFilesDeleteFileset } from '@nemo/sdk/generated/platform/files';
import type { FilesetOutput } from '@nemo/sdk/generated/platform/schema';
import { invalidateDatasetCaches } from '@studio/api/datasets/invalidateDatasetCaches';
import { DatasetCreateModal } from '@studio/components/DatasetCreateModal';
import { DatasetCreateModalMode } from '@studio/components/DatasetCreateModal/constants';
import { getDeleteFilesetsDescription } from '@studio/constants/filesets';
import { type FC, useState } from 'react';

export interface FilesetActionMenuProps {
  fileset: FilesetOutput;
  onFilesetUpdated?: (fileset: FilesetOutput) => void;
  onFilesetDeleted?: (fileset: FilesetOutput) => void;
  /** Lowercase singular noun used in the delete dialog (default: fileset). */
  entity?: string;
  /** Control the edit modal from outside, e.g. so the command palette can open it. */
  editOpen?: boolean;
  onEditOpenChange?: (open: boolean) => void;
}

export const FilesetActionMenu: FC<FilesetActionMenuProps> = ({
  fileset,
  onFilesetUpdated,
  onFilesetDeleted,
  entity = 'fileset',
  editOpen,
  onEditOpenChange,
}) => {
  const [modalOpen, setModalOpen] = useState<'edit' | 'delete' | undefined>(undefined);
  const isEditOpen = editOpen ?? modalOpen === 'edit';
  const { mutateAsync: deleteFileset } = useFilesDeleteFileset({
    mutation: {
      onSuccess: (_data, variables) => {
        invalidateDatasetCaches(variables.workspace, variables.name, ['list']);
      },
    },
  });

  const handleDeleteFileset = async (): Promise<boolean> => {
    try {
      if (!fileset?.workspace || !fileset?.name) {
        throw new Error('Fileset workspace or name is undefined');
      }
      await deleteFileset({ workspace: fileset.workspace, name: fileset.name });
      onFilesetDeleted?.(fileset);
      return true;
    } catch (error) {
      logger.error('Failed to delete fileset', error);
      return false;
    }
  };

  const handleModalClose = () => {
    setModalOpen(undefined);
    onEditOpenChange?.(false);
  };

  const openEdit = () => {
    if (onEditOpenChange) {
      onEditOpenChange(true);
    } else {
      setModalOpen('edit');
    }
  };

  const handleFilesetUpdated = (updatedFileset: FilesetOutput) => {
    onFilesetUpdated?.(updatedFileset);
    handleModalClose();
  };

  return (
    <>
      <QuickActionsMenuRoot
        ariaLabel="Open fileset actions menu"
        actions={[{ label: 'Edit', onSelect: openEdit }]}
        deleteAction={{ onSelect: () => setModalOpen('delete') }}
      />

      {isEditOpen && (
        <DatasetCreateModal
          dataset={fileset}
          mode={DatasetCreateModalMode.Edit}
          onClose={handleModalClose}
          onDatasetUpdated={handleFilesetUpdated}
          open={isEditOpen}
        />
      )}

      {modalOpen === 'delete' && (
        <DeleteConfirmationModal
          open={modalOpen === 'delete'}
          onClose={handleModalClose}
          onDelete={handleDeleteFileset}
          entity={entity}
          ids={[fileset.name]}
          description={getDeleteFilesetsDescription(entity, 1)}
        />
      )}
    </>
  );
};
