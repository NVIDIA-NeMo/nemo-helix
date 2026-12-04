// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { RegisterAgentRequestConfig } from '@nemo/sdk/generated/agents/schema/RegisterAgentRequestConfig';
import { filesFindGitRepositoryFiles } from '@nemo/sdk/generated/platform/files';
import type {
  FindGitRepositoryFilesRequest,
  FindGitRepositoryFilesResponse,
} from '@nemo/sdk/generated/platform/schema';
import {
  AGENT_CONFIG_FILENAME,
  AGENT_CONFIG_PATTERNS,
  IGNORED_DIRECTORIES,
  MAX_DISCOVERED_CONFIG_READS,
} from '@studio/routes/agents/AgentsListRoute/NewAgentModal/const';
import {
  type AgentConfigMatch,
  agentConfigCandidates,
  findAgentConfig,
  pathCollator,
} from '@studio/routes/agents/AgentsListRoute/NewAgentModal/utils';
import { skipToken, useQuery } from '@tanstack/react-query';

export type RepositoryLookupStorage = FindGitRepositoryFilesRequest['storage'];

export interface AgentDirectory {
  /** Relative to the storage path; empty for the storage path itself. */
  path: string;
  configFile: string;
  config: RegisterAgentRequestConfig;
}

export interface RepositoryAgents {
  directories: AgentDirectory[];
  problems: string[];
  /** Directories that may hold an agent config but were not read, to bound the GitHub requests one lookup makes. */
  unchecked: string[];
}

// .github and other dotted directories hold tooling YAML, not agents.
const LOOKUP_EXCLUDE = ['.*', ...IGNORED_DIRECTORIES];

const joinPath = (directory: string, name: string): string =>
  directory ? `${directory}/${name}` : name;

// A lone YAML file that is not named agent.yaml is just some other file, not a broken config.
const isBrokenAgentYaml = (
  match: AgentConfigMatch
): match is Extract<AgentConfigMatch, { kind: 'invalid' }> =>
  match.kind === 'invalid' && match.path === AGENT_CONFIG_FILENAME;

const namesByDirectory = (paths: readonly string[]): Map<string, string[]> => {
  const directories = new Map<string, string[]>();
  for (const path of paths) {
    const slash = path.lastIndexOf('/');
    const directory = slash === -1 ? '' : path.slice(0, slash);
    const names = directories.get(directory) ?? [];
    names.push(path.slice(slash + 1));
    directories.set(directory, names);
  }
  return directories;
};

/** Applies {@link findAgentConfig} to each directory of a find-files lookup, from the text it returned. */
export const agentsInRepository = async ({
  paths = [],
  contents = {},
}: FindGitRepositoryFilesResponse): Promise<RepositoryAgents> => {
  const directories: AgentDirectory[] = [];
  const problems: string[] = [];
  const unchecked: string[] = [];

  for (const [directory, names] of namesByDirectory(paths)) {
    const textOf = (name: string): string | undefined => contents[joinPath(directory, name)];
    if (agentConfigCandidates(names).some((name) => textOf(name) === undefined)) {
      unchecked.push(directory);
      continue;
    }

    const match = await findAgentConfig(names, async (name) => textOf(name) ?? '');
    const where = directory || 'The repository root';
    if (match.kind === 'found') {
      directories.push({ path: directory, configFile: match.path, config: match.config });
    } else if (match.kind === 'ambiguous') {
      problems.push(`${where} holds more than one agent config (${match.paths.join(', ')}).`);
    } else if (isBrokenAgentYaml(match)) {
      problems.push(directory ? `${directory}/${match.problem}` : match.problem);
    }
  }

  directories.sort((left, right) => pathCollator.compare(left.path, right.path));
  return { directories, problems, unchecked };
};

export const REPOSITORY_AGENTS_QUERY_KEY = 'repository-agents';

/** The directories under a repository storage's path whose agent config resolves, read before anything is created. */
export const useRepositoryAgents = (
  workspace: string,
  storage: RepositoryLookupStorage | undefined
) =>
  useQuery({
    queryKey: [REPOSITORY_AGENTS_QUERY_KEY, workspace, storage],
    queryFn: storage
      ? async ({ signal }) =>
          agentsInRepository(
            await filesFindGitRepositoryFiles(
              workspace,
              {
                storage,
                file_name: AGENT_CONFIG_FILENAME,
                file_patterns: AGENT_CONFIG_PATTERNS,
                exclude: LOOKUP_EXCLUDE,
                read_limit: MAX_DISCOVERED_CONFIG_READS,
              },
              signal
            )
          )
      : skipToken,
    enabled: Boolean(workspace),
    staleTime: Infinity,
    retry: false,
  });
