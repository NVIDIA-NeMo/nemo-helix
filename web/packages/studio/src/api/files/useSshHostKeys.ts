// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { filesFindGitRepositoryFiles } from '@nemo/sdk/generated/platform/files';
import type { SshHostKey } from '@nemo/sdk/generated/platform/schema';
import { sshHostOf } from '@studio/routes/agents/AgentsListRoute/NewAgentModal/git';
import { type UseQueryResult, useQuery } from '@tanstack/react-query';

export interface SshHostKeysLookup {
  scan: UseQueryResult<SshHostKey[], Error>;
  settled: boolean;
}

export const SSH_HOST_KEYS_QUERY_KEY = 'ssh-host-keys';

/** The keys an SSH remote's host presents: find-files without known_hosts reads nothing and returns them. */
export const useSshHostKeys = (workspace: string, url: string | undefined): SshHostKeysLookup => {
  const host = url ? sshHostOf(url) : undefined;
  const scan = useQuery({
    queryKey: [SSH_HOST_KEYS_QUERY_KEY, workspace, host],
    queryFn: async ({ signal }) => {
      const { host_keys } = await filesFindGitRepositoryFiles(
        workspace,
        { storage: { type: 'git', url: url ?? '' } },
        signal
      );
      return host_keys ?? [];
    },
    enabled: Boolean(workspace && host),
    staleTime: Infinity,
    retry: false,
  });
  return { scan, settled: !scan.isFetching };
};
