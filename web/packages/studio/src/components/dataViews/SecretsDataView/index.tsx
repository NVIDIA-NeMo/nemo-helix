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
import type {
  HelixSecretResponse,
  HelixSecretResponsesPage,
} from '@nemo/sdk/generated/platform/schema';
import {
  getSecretsDeleteSecretMutationKey,
  getSecretsListSecretsQueryKey,
  type SecretsDeleteSecretMutationError,
  type SecretsDeleteSecretMutationVariables,
  useSecretsDeleteSecret,
  useSecretsListSecrets,
} from '@nemo/sdk/generated/platform/secrets';
import { Stack, Text } from '@nvidia/foundations-react-core';
import { EditSecretModal } from '@studio/routes/SecretsListRoute/EditSecretModal';
import {
  keepPreviousData,
  type QueryKey,
  useMutationState,
  useQueryClient,
} from '@tanstack/react-query';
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

interface RemovedSecret {
  queryKey: QueryKey;
  secret: HelixSecretResponse;
  index: number;
}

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

  const listQueries = { queryKey: getSecretsListSecretsQueryKey(workspace) };
  const mutationKey = [...getSecretsDeleteSecretMutationKey(), workspace];
  const deleteSecretMutation = useSecretsDeleteSecret<
    SecretsDeleteSecretMutationError,
    RemovedSecret[]
  >({
    mutation: {
      mutationKey,
      onMutate: async ({ name }) => {
        await queryClient.cancelQueries(listQueries);
        const removed: RemovedSecret[] = [];
        for (const [queryKey, page] of queryClient.getQueriesData<HelixSecretResponsesPage>(
          listQueries
        )) {
          const index = page?.data.findIndex((secret) => secret.name === name) ?? -1;
          if (page && index !== -1) {
            removed.push({ queryKey, secret: page.data[index]!, index });
            queryClient.setQueryData(queryKey, { ...page, data: page.data.toSpliced(index, 1) });
          }
        }
        return removed;
      },
      onError: (_error, { name }, removed) => {
        for (const { queryKey, secret, index } of removed ?? []) {
          queryClient.setQueryData<HelixSecretResponsesPage>(queryKey, (page) =>
            page && !page.data.some((row) => row.name === name)
              ? { ...page, data: page.data.toSpliced(index, 0, secret) }
              : page
          );
        }
      },
      onSuccess: async (_data, { name }) => {
        // A refetch during the delete may have put the row back in the cache.
        await queryClient.cancelQueries(listQueries);
        queryClient.setQueriesData<HelixSecretResponsesPage>(listQueries, (page) => {
          const index = page?.data.findIndex((secret) => secret.name === name) ?? -1;
          return page && index !== -1 ? { ...page, data: page.data.toSpliced(index, 1) } : page;
        });
      },
      onSettled: () => {
        void queryClient.invalidateQueries(listQueries);
      },
    },
  });

  // Another delete can refresh these pages while this workspace still has pending deletes.
  const pendingDeletes = useMutationState({
    filters: { mutationKey, exact: true, status: 'pending' },
    select: ({ state }) => (state.variables as SecretsDeleteSecretMutationVariables).name,
  });

  // The API does not support server-side search.
  const searchBar = dataViewState.searchBar.state;
  const filteredSecrets = useMemo(() => {
    const secrets = data?.data ?? [];
    if (!searchBar && pendingDeletes.length === 0) {
      return secrets;
    }
    const search = searchBar.toLowerCase();
    return secrets.filter(
      ({ name }) =>
        !pendingDeletes.includes(name) && (!search || name.toLowerCase().includes(search))
    );
  }, [data?.data, pendingDeletes, searchBar]);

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
