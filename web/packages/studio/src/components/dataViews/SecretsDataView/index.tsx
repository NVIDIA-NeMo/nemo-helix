/*
 * SPDX-FileCopyrightText: Copyright (c) 2022-2023 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
 * SPDX-License-Identifier: Apache-2.0
 *
 * NVIDIA CORPORATION, its affiliates and licensors retain all intellectual
 * property and proprietary rights in and to this material, related
 * documentation and any modifications thereto. Any use, reproduction,
 * disclosure or distribution of this material and related documentation
 * without an express license agreement from NVIDIA CORPORATION or
 * its affiliates is strictly prohibited.
 */

import { getErrorMessage } from '@nemo/common/src/api/common/utils';
import {
  ROW_ACTIONS_COLUMN_SIZE,
  StudioDataView,
} from '@nemo/common/src/components/DataView/StudioDataView';
import { DeleteConfirmationModal } from '@nemo/common/src/components/DeleteConfirmationModal';
import { EntityEmptyState } from '@nemo/common/src/components/EntityEmptyState';
import { ErrorPanel } from '@nemo/common/src/components/ErrorPanel';
import { QuickActionsMenuRoot } from '@nemo/common/src/components/QuickActionsMenu/QuickActionsMenuRoot';
import { RelativeTime } from '@nemo/common/src/components/RelativeTime';
import { useStudioDataViewState } from '@nemo/common/src/hooks/useStudioDataViewState';
import type { HelixSecretResponse } from '@nemo/sdk/generated/platform/schema';
import {
  getSecretsDeleteSecretMutationKey,
  getSecretsListSecretsQueryKey,
  type SecretsDeleteSecretMutationVariables,
  useSecretsDeleteSecret,
  useSecretsListSecrets,
} from '@nemo/sdk/generated/platform/secrets';
import { Stack, Text } from '@nvidia/foundations-react-core';
import { dropFromCachedPages, usePendingVariables } from '@studio/api/optimisticRows';
import { EditSecretModal } from '@studio/routes/SecretsListRoute/EditSecretModal';
import { keepPreviousData, useQueryClient } from '@tanstack/react-query';
import { type ComponentProps, type FC, useCallback, useEffect, useMemo, useState } from 'react';

export interface SecretsDataViewProps {
  workspace: string;
  onCreate?: () => void;
  attributes?: {
    Stack?: React.ComponentProps<typeof Stack>;
  };
}

type SecretWithId = HelixSecretResponse & { id: string };

type ModalState = 'delete' | 'edit' | 'none';

export const SecretsDataView: FC<SecretsDataViewProps> = ({ workspace, onCreate, attributes }) => {
  const queryClient = useQueryClient();
  const dataViewState = useStudioDataViewState({
    defaultSort: [{ id: 'created_at', desc: true }],
  });
  const {
    state: { pageIndex, pageSize },
    set: setPagination,
  } = dataViewState.pagination;

  const [modalSecret, setModalSecret] = useState<HelixSecretResponse>();
  const [modalOpen, setModalOpen] = useState<ModalState>('none');

  const { data, isPending, isPlaceholderData, isFetching, isSuccess, error } =
    useSecretsListSecrets(
      workspace,
      {
        page: pageIndex + 1,
        page_size: pageSize,
      },
      {
        query: {
          placeholderData: keepPreviousData,
        },
      }
    );

  const pagination = data?.pagination;
  const totalPages = pagination?.total_pages;
  useEffect(() => {
    if (totalPages === undefined || !isSuccess || isPlaceholderData || isFetching) {
      return;
    }
    const lastPageIndex = Math.max(0, totalPages - 1);
    if (pageIndex > lastPageIndex) {
      setPagination({ pageIndex: lastPageIndex, pageSize });
    }
  }, [totalPages, isSuccess, isPlaceholderData, isFetching, pageIndex, pageSize, setPagination]);

  const listQueryKey = getSecretsListSecretsQueryKey(workspace);
  const mutationKey = [...getSecretsDeleteSecretMutationKey(), workspace];
  const deleteSecretMutation = useSecretsDeleteSecret({
    mutation: {
      mutationKey,
      onSuccess: async (_data, { name }) => {
        await queryClient.cancelQueries({ queryKey: listQueryKey });
        dropFromCachedPages<HelixSecretResponse>(
          queryClient,
          listQueryKey,
          (row) => row.name === name
        );
      },
      onSettled: () => {
        void queryClient.invalidateQueries({ queryKey: listQueryKey });
      },
    },
  });

  const pendingDeletes = usePendingVariables<SecretsDeleteSecretMutationVariables>(mutationKey);
  const pendingNames = useMemo(
    () => new Set(pendingDeletes.map(({ name }) => name)),
    [pendingDeletes]
  );

  // The API does not support server-side search.
  const searchBar = dataViewState.searchBar.state;
  const filteredSecrets = useMemo(() => {
    const secrets = data?.data ?? [];
    if (!searchBar && pendingNames.size === 0) {
      return secrets;
    }
    const search = searchBar.toLowerCase();
    return secrets.filter(
      ({ name }) => !pendingNames.has(name) && (!search || name.toLowerCase().includes(search))
    );
  }, [data?.data, pendingNames, searchBar]);

  // Add id to each secret for DataView
  const secretsWithId = useMemo<SecretWithId[]>(
    () =>
      filteredSecrets.map((secret: HelixSecretResponse) => ({
        ...secret,
        id: `${secret.workspace}/${secret.name}`,
      })),
    [filteredSecrets]
  );

  const handleModalClose = () => {
    setModalOpen('none');
  };

  const handleDeleteSecret = async () => {
    const name = modalSecret?.name;
    if (!name) {
      return false;
    }

    handleModalClose();
    if (
      !isPlaceholderData &&
      pageIndex > 0 &&
      pageIndex + 1 === totalPages &&
      data?.data.some((row) => row.name === name) &&
      data.data.every((row) => row.name === name || pendingNames.has(row.name))
    ) {
      setPagination({ pageIndex: pageIndex - 1, pageSize });
    }
    await deleteSecretMutation.mutateAsync({ workspace, name });
    return true;
  };

  // Column definitions
  const makeColumns: ComponentProps<typeof StudioDataView<SecretWithId>>['makeColumns'] =
    useCallback(
      ({ accessor }, { rowActionsColumn }) => [
        accessor('name', {
          header: 'Name',
          enableSorting: false,
          size: 175,
        }),
        accessor('description', {
          header: 'Description',
          cell({ row }) {
            const secret = row.original;
            return (
              <Text className="truncate" title={secret.description}>
                {secret.description || '-'}
              </Text>
            );
          },
        }),
        accessor('created_at', {
          header: 'Created',
          enableSorting: true,
          size: 150,
          cell({ row }) {
            return row.original.created_at ? (
              <RelativeTime datetime={row.original.created_at} />
            ) : (
              <Text>-</Text>
            );
          },
        }),
        rowActionsColumn({
          size: ROW_ACTIONS_COLUMN_SIZE,
          enableResizing: false,
          cell: ({ row: { original: secret } }) => (
            <QuickActionsMenuRoot
              actions={[
                {
                  label: 'Edit',
                  onSelect: () => {
                    setModalSecret(secret);
                    setModalOpen('edit');
                  },
                },
              ]}
              deleteAction={{
                onSelect: () => {
                  setModalSecret(secret);
                  setModalOpen('delete');
                },
              }}
            />
          ),
        }),
      ],
      []
    );

  return (
    <Stack gap="density-2xl" {...attributes?.Stack}>
      <StudioDataView
        dataViewState={dataViewState}
        searchField="name"
        makeColumns={makeColumns}
        attributes={{
          DataViewSearchBar: {
            placeholder: 'Search Secrets...',
          },
          DataViewRoot: {
            data: secretsWithId,
            totalCount: pagination?.total_results,
            requestStatus:
              !data && error ? 'error' : isPending || isPlaceholderData ? 'loading' : undefined,
          },
          DataViewTableContent: {
            renderEmptyState: ({ hasFiltersApplied, hasSearchApplied }) =>
              hasFiltersApplied || hasSearchApplied ? (
                <EntityEmptyState
                  entity="secrets"
                  variant="no-results"
                  onClearFilters={dataViewState.resetFilters}
                />
              ) : (
                <EntityEmptyState entity="secrets" variant="first-use" onCreate={onCreate} />
              ),
            renderErrorState: () => (
              <ErrorPanel
                errorMessage={getErrorMessage(error ?? new Error('Failed to fetch secrets'))}
              />
            ),
          },
        }}
      />

      <DeleteConfirmationModal
        open={modalOpen === 'delete'}
        entity="secret"
        ids={modalSecret ? [modalSecret.name] : []}
        description="Anything that uses this secret loses access to its value."
        onDelete={handleDeleteSecret}
        onClose={handleModalClose}
      />

      {modalOpen === 'edit' && modalSecret && (
        <EditSecretModal
          workspace={workspace}
          secret={modalSecret}
          open
          onClose={handleModalClose}
        />
      )}
    </Stack>
  );
};
