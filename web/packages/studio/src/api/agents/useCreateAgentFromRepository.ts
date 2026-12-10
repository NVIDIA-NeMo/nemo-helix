// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  getErrorMessage,
  isBadRequestError,
  isNotFoundError,
} from '@nemo/common/src/api/common/utils';
import { FABRIC_CONFIG_FORMAT } from '@nemo/common/src/utils/agents';
import { agentsRegisterAgent } from '@nemo/sdk/generated/agents/agents';
import type { Agent } from '@nemo/sdk/generated/agents/schema/Agent';
import type { RegisterAgentRequestConfig } from '@nemo/sdk/generated/agents/schema/RegisterAgentRequestConfig';
import {
  filesCreateFileset,
  filesDownloadFile,
  filesListFilesetFiles,
} from '@nemo/sdk/generated/platform/files';
import type { GitStorageConfig, GithubStorageConfig } from '@nemo/sdk/generated/platform/schema';
import { AgentSource, agentSourceLabels } from '@studio/api/agents/agentSource';
import { claimFileset, rollbackFileset } from '@studio/api/agents/agentSpecFileset';
import {
  AGENT_CONFIG_FILENAME,
  AGENT_SPEC_DIR_FIELD,
  MAX_DISCOVERED_CONFIG_READS,
} from '@studio/routes/agents/AgentsListRoute/NewAgentModal/const';
import {
  agentConfigCandidates,
  type AgentConfigMatch,
  agentSpecFilesetName,
  bindDefaultModel,
  findAgentConfig,
  isIgnoredPath,
  parseAgentConfig,
  pathCollator,
} from '@studio/routes/agents/AgentsListRoute/NewAgentModal/utils';
import { type UseMutationOptions, useMutation } from '@tanstack/react-query';
import { AxiosError } from 'axios';

type RepositoryStorage = GithubStorageConfig | GitStorageConfig;

export interface AgentDirectory {
  path: string;
  configFile: string;
}

interface Discovery {
  directories: AgentDirectory[];
  problems: string[];
  reads: number;
  skipped: boolean;
}

const CONFIG_RULE = `An agent config is a YAML file that sets config_format: ${FABRIC_CONFIG_FORMAT}.`;

const notFoundMessage = (
  sourceLabel: string,
  { directories, problems, reads, skipped }: Discovery
): string => {
  const parts =
    directories.length > 0
      ? [`There is no agent config at the root of ${sourceLabel}. Choose an agent directory below.`]
      : [`There is no agent config in ${sourceLabel}. ${CONFIG_RULE}`];
  if (problems.length > 0) {
    parts.push(`These configs could not be used: ${problems.join(' ')}`);
  } else if (directories.length === 0) {
    parts.push('Check the branch.');
  }
  if (skipped) {
    parts.push(
      `Only ${reads} YAML files were read, to stay within GitHub's request limits, so add the agent's directory to the repository URL if it is not listed.`
    );
  }
  return parts.join(' ');
};

/** The fileset root has no agent config; `directories` are the ones below it that do. */
export class AgentConfigNotFoundError extends Error {
  readonly directories: readonly AgentDirectory[];

  constructor(sourceLabel: string, discovery: Discovery, options?: ErrorOptions) {
    super(notFoundMessage(sourceLabel, discovery), options);
    this.directories = discovery.directories;
  }
}

type ReadText = (path: string) => Promise<string>;

const joinPath = (...parts: string[]): string => parts.filter(Boolean).join('/');

/** The listed paths inside `directory`, relative to it. */
const pathsWithin = (directory: string, paths: readonly string[]): string[] => {
  if (!directory) {
    return [...paths];
  }
  const prefix = `${directory}/`;
  return paths.filter((path) => path.startsWith(prefix)).map((path) => path.slice(prefix.length));
};

// isIgnoredPath keeps dotfiles and .github, whose YAML is tooling config, not agents.
const isHiddenPath = (path: string): boolean =>
  path.split('/').some((segment) => segment.startsWith('.'));

const filesByDirectory = (paths: readonly string[]): Map<string, string[]> => {
  const directories = new Map<string, string[]>();
  for (const path of paths) {
    if (isIgnoredPath(path) || isHiddenPath(path)) {
      continue;
    }
    const slash = path.lastIndexOf('/');
    const directory = slash === -1 ? '' : path.slice(0, slash);
    const names = directories.get(directory) ?? [];
    names.push(path.slice(slash + 1));
    directories.set(directory, names);
  }
  return directories;
};

interface Candidate {
  directory: string;
  names: string[];
  reads: number;
}

const discoveryRank = ({ directory, names }: Candidate): number => {
  if (directory === '') {
    return 0;
  }
  if (names.includes(AGENT_CONFIG_FILENAME)) {
    return 1;
  }
  return 2;
};

const depthOf = (directory: string): number => directory.split('/').length;

const byDiscoveryOrder = (left: Candidate, right: Candidate): number =>
  discoveryRank(left) - discoveryRank(right) ||
  depthOf(left.directory) - depthOf(right.directory) ||
  pathCollator.compare(left.directory, right.directory);

// A lone YAML file that is not named agent.yaml is just some other file, not a broken config.
const isBrokenAgentYaml = (
  match: AgentConfigMatch
): match is Extract<AgentConfigMatch, { kind: 'invalid' }> =>
  match.kind === 'invalid' && match.path === AGENT_CONFIG_FILENAME;

const withinBudget = (candidates: Candidate[]): { checked: Candidate[]; reads: number } => {
  const checked: Candidate[] = [];
  let reads = 0;
  for (const candidate of candidates) {
    if (reads + candidate.reads > MAX_DISCOVERED_CONFIG_READS) {
      continue;
    }
    reads += candidate.reads;
    checked.push(candidate);
  }
  return { checked, reads };
};

const discoverAgentConfig = async (
  workspace: string,
  filesetName: string,
  sourceLabel: string,
  specDir: string,
  readText: ReadText,
  notFound: unknown
): Promise<RegisterAgentRequestConfig> => {
  let listed: string[];
  try {
    const { data } = await filesListFilesetFiles(
      workspace,
      filesetName,
      specDir ? { path: specDir } : undefined
    );
    listed = pathsWithin(
      specDir,
      data.map((file) => file.path)
    );
  } catch (error) {
    throw new Error(`Could not list the files in ${sourceLabel}. ${await responseDetail(error)}`, {
      cause: error,
    });
  }

  const candidates = [...filesByDirectory(listed)]
    .map(([directory, names]) => ({
      directory,
      names,
      reads: agentConfigCandidates(names).length,
    }))
    .filter(({ reads }) => reads > 0)
    .sort(byDiscoveryOrder);
  const { checked, reads } = withinBudget(candidates);

  const root = checked.find(({ directory }) => directory === '');
  if (root) {
    const match = await findAgentConfig(root.names, readText);
    if (match.kind === 'found') {
      return match.config;
    }
    if (match.kind === 'ambiguous') {
      throw new Error(
        `${sourceLabel} holds more than one agent config (${match.paths.join(', ')}). Keep one per directory.`,
        { cause: notFound }
      );
    }
    if (isBrokenAgentYaml(match)) {
      throw new Error(match.problem, { cause: notFound });
    }
  }

  const matches = await Promise.all(
    checked
      .filter(({ directory }) => directory !== '')
      .map(async ({ directory, names }) => ({
        directory,
        match: await findAgentConfig(names, (name) => readText(`${directory}/${name}`)),
      }))
  );

  const directories: AgentDirectory[] = [];
  const problems: string[] = [];
  for (const { directory, match } of matches) {
    if (match.kind === 'found') {
      directories.push({ path: directory, configFile: match.path });
    } else if (match.kind === 'ambiguous') {
      problems.push(`${directory} holds more than one agent config (${match.paths.join(', ')}).`);
    } else if (isBrokenAgentYaml(match)) {
      problems.push(`${directory}/${match.problem}`);
    }
  }
  directories.sort((left, right) => pathCollator.compare(left.path, right.path));

  throw new AgentConfigNotFoundError(
    sourceLabel,
    { directories, problems, reads, skipped: checked.length < candidates.length },
    { cause: notFound }
  );
};

export interface CreateAgentFromRepositoryParams {
  workspace: string;
  name: string;
  storage: RepositoryStorage;
  /** How the repository is named in the fileset description and error text. */
  sourceLabel: string;
  configPath?: string;
  defaultModel?: string;
  /**
   * The directory holding the agent config when the fileset is rooted above it, so the agent can
   * include files from elsewhere in the repository. Omit when the fileset is the agent's directory.
   */
  specDir?: string;
  replaceOrphanedFileset?: boolean;
}

/** Reads the agent config back through the files API, so repository credentials never reach the browser. */
export const createAgentFromRepository = async ({
  workspace,
  name,
  storage,
  sourceLabel,
  configPath = AGENT_CONFIG_FILENAME,
  defaultModel,
  specDir,
  replaceOrphanedFileset = false,
}: CreateAgentFromRepositoryParams): Promise<Agent> => {
  const filesetName = agentSpecFilesetName(name);

  await claimFileset(workspace, name, filesetName, replaceOrphanedFileset);

  try {
    await filesCreateFileset(workspace, {
      name: filesetName,
      description: `Agent spec for ${name}, from ${sourceLabel}`,
      storage,
      ...(specDir ? { custom_fields: { [AGENT_SPEC_DIR_FIELD]: specDir } } : {}),
    });
  } catch (error) {
    if (!isBadRequestError(error)) {
      throw error;
    }
    throw new Error(`${getErrorMessage(error as Error)}. ${accessHint(storage)}`, {
      cause: error,
    });
  }

  try {
    const config = bindDefaultModel(
      await readAgentConfig(workspace, filesetName, sourceLabel, configPath, specDir ?? ''),
      defaultModel
    );

    return await agentsRegisterAgent(workspace, {
      name,
      description: typeof config.description === 'string' ? config.description : '',
      config,
      config_format: FABRIC_CONFIG_FORMAT,
      labels: agentSourceLabels('ssh_key_secret' in storage ? AgentSource.Git : AgentSource.GitHub),
    });
  } catch (error) {
    await rollbackFileset(workspace, filesetName);
    if (error instanceof Error && isBadRequestError(error.cause)) {
      throw new Error(`${error.message} ${accessHint(storage)}`, { cause: error.cause });
    }
    throw error;
  }
};

// A 502 covers both a refused token and GitHub being down; its detail already says which.
const readFailure = async (path: string, sourceLabel: string, error: unknown): Promise<Error> =>
  new Error(`Could not read ${path} from ${sourceLabel}. ${await responseDetail(error)}`, {
    cause: error,
  });

const readAgentConfig = async (
  workspace: string,
  filesetName: string,
  sourceLabel: string,
  configPath: string,
  specDir: string
): Promise<RegisterAgentRequestConfig> => {
  const download: ReadText = async (path) =>
    (await filesDownloadFile(workspace, filesetName, joinPath(specDir, path))).text();

  let text: string;
  try {
    text = await download(configPath);
  } catch (error) {
    if (!isNotFoundError(error)) {
      throw await readFailure(configPath, sourceLabel, error);
    }
    const readText: ReadText = async (path) => {
      try {
        return await download(path);
      } catch (readError) {
        throw await readFailure(path, sourceLabel, readError);
      }
    };
    return discoverAgentConfig(workspace, filesetName, sourceLabel, specDir, readText, error);
  }
  return parseAgentConfig(text, configPath);
};

// Downloads use a blob response type, so the platform's JSON detail arrives as a Blob.
const responseDetail = async (error: unknown): Promise<string> => {
  const data = error instanceof AxiosError ? error.response?.data : undefined;
  if (data instanceof Blob) {
    try {
      const parsed: unknown = JSON.parse(await data.text());
      const detail = (parsed as { detail?: unknown } | null)?.detail;
      if (typeof detail === 'string') {
        return detail;
      }
    } catch {
      // Not JSON; fall through to the generic message.
    }
  }
  return getErrorMessage(error as Error);
};

const accessHint = (storage: RepositoryStorage): string => {
  if ('ssh_key_secret' in storage) {
    return `Also check that the key in "${storage.ssh_key_secret}" can read this repository.`;
  }
  if (storage.token_secret) {
    return `Also check that the token in "${storage.token_secret}" can read this repository.`;
  }
  return 'If the repository is private, choose an access token secret.';
};

export type UseCreateAgentFromRepositoryOptions = Omit<
  UseMutationOptions<Agent, Error, CreateAgentFromRepositoryParams>,
  'mutationFn'
>;

export const useCreateAgentFromRepository = (options?: UseCreateAgentFromRepositoryOptions) =>
  useMutation({ ...options, mutationFn: createAgentFromRepository });
