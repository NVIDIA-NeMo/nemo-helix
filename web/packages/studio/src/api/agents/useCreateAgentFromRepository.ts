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
import type { GithubStorageConfig } from '@nemo/sdk/generated/platform/schema';
import { AgentSource, agentSourceLabels } from '@studio/api/agents/agentSource';
import { claimFileset, rollbackFileset } from '@studio/api/agents/agentSpecFileset';
import {
  AGENT_CONFIG_FILENAME,
  MAX_DISCOVERED_CONFIG_READS,
} from '@studio/routes/agents/AgentsListRoute/NewAgentModal/const';
import {
  agentConfigCandidates,
  agentSpecFilesetName,
  bindDefaultModel,
  findAgentConfig,
  isIgnoredPath,
  parseAgentConfig,
} from '@studio/routes/agents/AgentsListRoute/NewAgentModal/utils';
import { type UseMutationOptions, useMutation } from '@tanstack/react-query';
import { AxiosError } from 'axios';

/** A directory below the fileset root, relative to it, and the name of the agent config it holds. */
export interface AgentDirectory {
  path: string;
  configFile: string;
}

const CONFIG_RULE = `An agent config is a YAML file that sets config_format: ${FABRIC_CONFIG_FORMAT}.`;

const readLimitNote = (limited: boolean): string =>
  limited
    ? ` Only the first ${MAX_DISCOVERED_CONFIG_READS} YAML files below the root were checked, so add the agent's directory to the repository URL if it is not listed.`
    : '';

/** The fileset root has no agent config; `directories` are the ones below it that do. */
export class AgentConfigNotFoundError extends Error {
  constructor(
    sourceLabel: string,
    readonly directories: readonly AgentDirectory[],
    limited: boolean,
    options?: ErrorOptions
  ) {
    const message =
      directories.length > 0
        ? `There is no agent config at the root of ${sourceLabel}. Choose an agent directory below.`
        : `There is no agent config in ${sourceLabel}. ${CONFIG_RULE} Check the branch.`;
    super(`${message}${readLimitNote(limited)}`, options);
  }
}

type ReadText = (path: string) => Promise<string>;

// isIgnoredPath keeps .github and other dot-directories, whose YAML is CI config, not agents.
const inHiddenDirectory = (path: string): boolean =>
  path
    .split('/')
    .slice(0, -1)
    .some((segment) => segment.startsWith('.'));

/** File names by the directory holding them, `''` for the root. */
const filesByDirectory = (paths: readonly string[]): Map<string, string[]> => {
  const directories = new Map<string, string[]>();
  for (const path of paths) {
    if (isIgnoredPath(path) || inHiddenDirectory(path)) {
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

const depthOf = (directory: string): number => directory.split('/').length;

/** Shallower directories are checked first, up to the read limit. */
const findAgentDirectories = async (
  directories: Map<string, string[]>,
  readText: ReadText
): Promise<{ found: AgentDirectory[]; limited: boolean }> => {
  const candidates = [...directories]
    .filter(([directory]) => directory !== '')
    .map(([directory, names]) => ({
      directory,
      names,
      reads: agentConfigCandidates(names).length,
    }))
    .filter(({ reads }) => reads > 0)
    .sort(
      (left, right) =>
        depthOf(left.directory) - depthOf(right.directory) ||
        left.directory.localeCompare(right.directory)
    );

  const checked: typeof candidates = [];
  let budget = MAX_DISCOVERED_CONFIG_READS;
  for (const candidate of candidates) {
    if (candidate.reads > budget) {
      break;
    }
    budget -= candidate.reads;
    checked.push(candidate);
  }

  const matches = await Promise.all(
    checked.map(async ({ directory, names }) => ({
      directory,
      match: await findAgentConfig(names, (name) => readText(`${directory}/${name}`)),
    }))
  );

  return {
    found: matches
      .flatMap(({ directory, match }) =>
        match.kind === 'found' ? [{ path: directory, configFile: match.path }] : []
      )
      .sort((left, right) => left.path.localeCompare(right.path)),
    limited: checked.length < candidates.length,
  };
};

/** Applies the upload rule to the fileset root, then offers the directories below it that hold a config. */
const discoverAgentConfig = async (
  workspace: string,
  filesetName: string,
  sourceLabel: string,
  readText: ReadText,
  notFound: unknown
): Promise<RegisterAgentRequestConfig> => {
  let listed: string[];
  try {
    const { data } = await filesListFilesetFiles(workspace, filesetName);
    listed = data.map((file) => file.path);
  } catch {
    throw new Error(
      `Could not find an agent config in ${sourceLabel}. Check that the branch and directory hold one. ${CONFIG_RULE}`,
      { cause: notFound }
    );
  }

  const directories = filesByDirectory(listed);
  const root = await findAgentConfig(directories.get('') ?? [], readText);
  if (root.kind === 'found') {
    return root.config;
  }
  if (root.kind === 'ambiguous') {
    throw new Error(
      `${sourceLabel} holds more than one agent config (${root.paths.join(', ')}). Keep one per directory.`,
      { cause: notFound }
    );
  }

  const { found, limited } = await findAgentDirectories(directories, readText);
  if (found.length === 0 && root.kind === 'invalid') {
    throw new Error(`${root.problem}${readLimitNote(limited)}`, { cause: notFound });
  }
  throw new AgentConfigNotFoundError(sourceLabel, found, limited, { cause: notFound });
};

export interface CreateAgentFromRepositoryParams {
  workspace: string;
  name: string;
  storage: GithubStorageConfig;
  /** How the repository is named in the fileset description and error text. */
  sourceLabel: string;
  /** The config file to read first, such as one found in an {@link AgentDirectory}. */
  configPath?: string;
  defaultModel?: string;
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
  replaceOrphanedFileset = false,
}: CreateAgentFromRepositoryParams): Promise<Agent> => {
  const filesetName = agentSpecFilesetName(name);

  await claimFileset(workspace, name, filesetName, replaceOrphanedFileset);

  try {
    await filesCreateFileset(workspace, {
      name: filesetName,
      description: `Agent spec for ${name}, from ${sourceLabel}`,
      storage,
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
      await readAgentConfig(workspace, filesetName, sourceLabel, configPath),
      defaultModel
    );

    return await agentsRegisterAgent(workspace, {
      name,
      description: typeof config.description === 'string' ? config.description : '',
      config,
      config_format: FABRIC_CONFIG_FORMAT,
      labels: agentSourceLabels(AgentSource.GitHub),
    });
  } catch (error) {
    await rollbackFileset(workspace, filesetName);
    throw error;
  }
};

const readAgentConfig = async (
  workspace: string,
  filesetName: string,
  sourceLabel: string,
  configPath: string
): Promise<RegisterAgentRequestConfig> => {
  const readText: ReadText = async (path) =>
    (await filesDownloadFile(workspace, filesetName, path)).text();

  let text: string;
  try {
    text = await readText(configPath);
  } catch (error) {
    if (isNotFoundError(error)) {
      return discoverAgentConfig(workspace, filesetName, sourceLabel, readText, error);
    }
    // A 502 covers both a refused token and GitHub being down; its detail already says which.
    throw new Error(
      `Could not read ${configPath} from ${sourceLabel}. ${await responseDetail(error)}`,
      { cause: error }
    );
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

const accessHint = (storage: GithubStorageConfig): string => {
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
