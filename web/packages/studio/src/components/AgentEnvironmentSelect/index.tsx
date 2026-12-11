// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getErrorMessage, getNextPageParam } from '@nemo/common/src/api/common/utils';
import {
  ControlledSearchableSelect,
  type SelectItemOption,
} from '@nemo/common/src/components/form/ControlledSearchableSelect';
import type { UseControllerComponentProps } from '@nemo/common/src/types';
import {
  agentsListEnvironments,
  getAgentsListEnvironmentsQueryKey,
} from '@nemo/sdk/generated/agents/agent-environments';
import { useInfiniteQuery } from '@tanstack/react-query';
import { type FC, useCallback, useMemo } from 'react';

const PAGE_SIZE = 20;

interface AgentEnvironmentSelectProps extends UseControllerComponentProps {
  workspace: string;
  /** When false, the environments query does not run (e.g. the modal is closed). */
  enabled?: boolean;
  disabled?: boolean;
}

/** Picks one of the workspace's agent environments by name, or `''` for none. */
export const AgentEnvironmentSelect: FC<AgentEnvironmentSelectProps> = ({
  workspace,
  enabled = true,
  disabled,
  useControllerProps,
  formFieldProps,
}) => {
  const { data, error, fetchNextPage, hasNextPage, isFetchingNextPage, isLoading } =
    useInfiniteQuery({
      queryKey: [...getAgentsListEnvironmentsQueryKey(workspace), 'infinite'] as const,
      queryFn: ({ signal, pageParam }) =>
        agentsListEnvironments(workspace, { page: pageParam, page_size: PAGE_SIZE }, signal),
      initialPageParam: 1,
      getNextPageParam,
      enabled: enabled && !!workspace,
    });

  const options = useMemo<SelectItemOption[]>(
    () => [
      { value: '', label: 'None' },
      ...(data?.pages ?? []).flatMap((page) =>
        page.data.flatMap((env) => (env.name ? [{ value: env.name, label: env.name }] : []))
      ),
    ],
    [data?.pages]
  );

  const loadMore = useCallback(async () => {
    if (hasNextPage && !isFetchingNextPage) {
      await fetchNextPage();
    }
  }, [fetchNextPage, hasNextPage, isFetchingNextPage]);

  return (
    <ControlledSearchableSelect
      useControllerProps={useControllerProps}
      options={options}
      onLoadMore={loadMore}
      hasMore={hasNextPage}
      isLoading={isLoading}
      isLoadingMore={isFetchingNextPage}
      disabled={disabled}
      searchPlaceholder="Search environments..."
      emptyMessage="No environments found"
      triggerPlaceholder="None"
      formFieldProps={{
        slotLabel: 'Environment',
        ...formFieldProps,
        ...(error
          ? { slotError: getErrorMessage(error, 'Could not load environments.'), status: 'error' }
          : {}),
      }}
    />
  );
};
