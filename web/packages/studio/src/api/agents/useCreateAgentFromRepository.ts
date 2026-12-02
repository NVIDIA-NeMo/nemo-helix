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
import {
  filesCreateFileset,
  filesDownloadFile,
  filesListFilesetFiles,
} from '@nemo/sdk/generated/platform/files';
import type { GitStorageConfig, GithubStorageConfig } from '@nemo/sdk/generated/platform/schema';
import { claimFileset, rollbackFileset } from '@studio/api/agents/agentSpecFileset';
import { AGENT_CONFIG_FILENAME } from '@studio/routes/agents/AgentsListRoute/NewAgentModal/const';
import {
  agentDirectoryOf,
  agentSpecFilesetName,
  bindDefaultModel,
  parseAgentConfig,
} from '@studio/routes/agents/AgentsListRoute/NewAgentModal/utils';
import { type UseMutationOptions, useMutation } from '@tanstack/react-query';
import { AxiosError } from 'axios';

type RepositoryStorage = GithubStorageConfig | GitStorageConfig;

/** The fileset has no agent.yaml at its root; `directories` are the ones below it that do. */
export class AgentConfigNotFoundError extends Error {
  constructor(
    sourceLabel: string,
    readonly directories: readonly string[],
    options?: ErrorOptions
  ) {
    super(
      directories.length > 0
        ? `There is no ${AGENT_CONFIG_FILENAME} in ${sourceLabel}. Choose an agent directory below.`
        : `There is no ${AGENT_CONFIG_FILENAME} anywhere in ${sourceLabel}. Check the branch.`,
      options
    );
  }
}

/** Directories under the fileset root holding an agent.yaml, relative to that root. */
const findAgentDirectories = async (workspace: string, filesetName: string): Promise<string[]> => {
  const { data } = await filesListFilesetFiles(workspace, filesetName);
  return data
    .map((file) => agentDirectoryOf(file.path))
    .filter((directory): directory is string => directory !== undefined)
    .sort();
};

export interface CreateAgentFromRepositoryParams {
  workspace: string;
  name: string;
  storage: RepositoryStorage;
  /** How the repository is named in the fileset description and error text. */
  sourceLabel: string;
  defaultModel?: string;
  replaceOrphanedFileset?: boolean;
}

/** Reads agent.yaml back through the files API, so repository credentials never reach the browser. */
export const createAgentFromRepository = async ({
  workspace,
  name,
  storage,
  sourceLabel,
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
      parseAgentConfig(await readAgentConfig(workspace, filesetName, sourceLabel)),
      defaultModel
    );

    return await agentsRegisterAgent(workspace, {
      name,
      description: typeof config.description === 'string' ? config.description : '',
      config,
      config_format: FABRIC_CONFIG_FORMAT,
    });
  } catch (error) {
    await rollbackFileset(workspace, filesetName);
    throw error;
  }
};

const readAgentConfig = async (
  workspace: string,
  filesetName: string,
  sourceLabel: string
): Promise<string> => {
  try {
    const blob = await filesDownloadFile(workspace, filesetName, AGENT_CONFIG_FILENAME);
    return await blob.text();
  } catch (error) {
    if (isNotFoundError(error)) {
      const directories = await findAgentDirectories(workspace, filesetName).catch(() => null);
      if (directories) {
        throw new AgentConfigNotFoundError(sourceLabel, directories, { cause: error });
      }
    }
    throw new Error(
      `Could not read ${AGENT_CONFIG_FILENAME} from ${sourceLabel}. ${await readFailureHint(error)}`,
      { cause: error }
    );
  }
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

// A 502 covers both a refused credential and the host being down; its detail already says which.
const readFailureHint = async (error: unknown): Promise<string> => {
  if (isNotFoundError(error)) {
    return `Check that the branch and directory hold ${AGENT_CONFIG_FILENAME}.`;
  }
  return responseDetail(error);
};

export const accessHint = (storage: RepositoryStorage): string => {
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
