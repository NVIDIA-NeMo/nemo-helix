// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { StudioDataView } from '@nemo/common/src/components/DataView/StudioDataView';
import { DeleteConfirmationModal } from '@nemo/common/src/components/DeleteConfirmationModal';
import { EntityEmptyState } from '@nemo/common/src/components/EntityEmptyState';
import { ErrorMessage } from '@nemo/common/src/components/ErrorMessage';
import { Trash } from '@nemo/icons/icons';
import { FilesetPurpose } from '@nemo/sdk/generated/platform/schema/FilesetPurpose';
import { Button } from '@nvidia/foundations-react-core';
import { DatasetCreateModal } from '@studio/components/DatasetCreateModal';
import { DatasetCreateModalMode } from '@studio/components/DatasetCreateModal/constants';
import { makeFilesetsTableColumns } from '@studio/components/FilesetsTable/columns';
import type { FilesetsTableProps } from '@studio/components/FilesetsTable/types';
import { useFilesetsTable } from '@studio/components/FilesetsTable/useFilesetsTable';
import { Loading } from '@studio/components/Layouts/Loading';
import { NewFilesetPanel } from '@studio/components/NewFilesetPanel';
import { getDeleteFilesetsDescription } from '@studio/constants/filesets';
import { DatasetBulkDeleteModal } from '@studio/routes/FilesetListRoute/DatasetBulkDeleteModal';
import { useBoolean } from '@studio/util/hooks/useBoolean';
import type { FC } from 'react';

export type { FilesetsTableProps } from '@studio/components/FilesetsTable/types';

/**
 * A table that displays a list of filesets with optional filtering, search, and bulk operations.
 */
export const FilesetsTable: FC<FilesetsTableProps> = ({
  onDatasetsSelected,
  onRowClick,
  enableActions = true,
  enableBulkDelete,
  enableFilters,
  enableSelection,
  selectionType,
  getDatasetRoute,
  renderRowActions,
  purposeFilter,
  attributes,
}) => {
  const {
    hasSearchOrFilters,
    dataViewState,
    modalDataset,
    setModalDataset,
    modalOpen,
    setModalOpen,
    datasetsResponse,
    datasets,
    refetch,
    isPending,
    isFetching,
    error,
    resetFilters,
    handleRowClick,
    handleDatasetDeleted,
    handleDeleteDataset,
    handleBulkDeleteSuccess,
    handleBulkDeleteSettled,
    handleModalClose,
  } = useFilesetsTable({
    onDatasetsSelected,
    onRowClick,
    enableFilters,
    enableSelection,
    selectionType,
    getDatasetRoute,
    purposeFilter,
  });

  const [createPanelOpen, openCreatePanel, closeCreatePanel] = useBoolean(false);
  // The empty state's create action is labeled "Create Model Fileset", so only offer it when the table can show model filesets.
  const canCreate = purposeFilter === undefined || purposeFilter === FilesetPurpose.model;

  // Column definitions
  const makeColumns = makeFilesetsTableColumns({
    enableSelection,
    selectionType,
    enableFilters,
    enableActions,
    renderRowActions,
    setModalDataset,
    setModalOpen,
    handleDatasetDeleted,
  });

  // Rendered second beside every list state, so it stays mounted when the list errors or reloads
  // under it (an upload rollback refetches the list) and keeps its draft for a retry.
  const panel = (
    <NewFilesetPanel
      open={createPanelOpen}
      onClose={closeCreatePanel}
      purpose={FilesetPurpose.model}
    />
  );

  if (isPending) {
    return (
      <>
        <Loading description="Loading filesets..." />
        {panel}
      </>
    );
  }

  if (error) {
    return (
      <>
        <ErrorMessage
          message="Failed to fetch filesets"
          slotFooter={
            <Button type="button" kind="tertiary" onClick={() => refetch()}>
              Retry
            </Button>
          }
        />
        {panel}
      </>
    );
  }

  // Table content
  const tableContent = (
    <>
      <StudioDataView
        dataViewState={dataViewState}
        searchField={enableFilters ? 'name' : undefined}
        makeColumns={makeColumns}
        onRowClick={handleRowClick}
        renderBulkActions={
          enableBulkDelete
            ? ({ selectedRows }) => (
                <DatasetBulkDeleteModal
                  entityLabel="Fileset"
                  selectedDatasets={selectedRows}
                  onConfirmSuccess={handleBulkDeleteSuccess}
                  onSettled={handleBulkDeleteSettled}
                  slotTrigger={
                    <Button kind="tertiary" aria-label="Delete selected filesets">
                      <Trash />
                      Delete
                    </Button>
                  }
                />
              )
            : undefined
        }
        attributes={{
          ...attributes,
          DataViewSearchBar: {
            placeholder: 'Search filesets...',
          },
          DataViewRoot: {
            data: datasets,
            totalCount: datasetsResponse?.pagination?.total_results,
            requestStatus: isFetching ? 'loading' : undefined,
          },
          DataViewTableContent: {
            // The hook's flag ignores the seeded default purposes, so an empty table is still "first use".
            renderEmptyState: () =>
              hasSearchOrFilters ? (
                <EntityEmptyState
                  entity="filesets"
                  variant="no-results"
                  onClearFilters={resetFilters}
                />
              ) : (
                <EntityEmptyState
                  entity="filesets"
                  variant="first-use"
                  onCreate={canCreate ? openCreatePanel : undefined}
                />
              ),
          },
        }}
      />

      {modalOpen === 'delete' && modalDataset && (
        <DeleteConfirmationModal
          open
          entity="fileset"
          ids={[modalDataset.name]}
          description={getDeleteFilesetsDescription('fileset', 1)}
          onDelete={handleDeleteDataset}
          onClose={handleModalClose}
        />
      )}

      {modalOpen === 'edit' && modalDataset && (
        <DatasetCreateModal
          dataset={modalDataset}
          mode={DatasetCreateModalMode.Edit}
          onClose={handleModalClose}
          open={modalOpen === 'edit'}
        />
      )}
    </>
  );

  return (
    <>
      {tableContent}
      {panel}
    </>
  );
};
