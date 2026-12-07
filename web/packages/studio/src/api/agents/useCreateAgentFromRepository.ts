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
import { filesCreateFileset, filesDownloadFile } from '@nemo/sdk/generated/platform/files';
import type { GitStorageConfig, GithubStorageConfig } from '@nemo/sdk/generated/platform/schema';
import { AgentSource, agentSourceLabels } from '@studio/api/agents/agentSource';
import { claimFileset, rollbackFileset } from '@studio/api/agents/agentSpecFileset';
import { AGENT_CONFIG_FILENAME } from '@studio/routes/agents/AgentsListRoute/NewAgentModal/const';
import {
  AGENT_CONFIG_RULE,
  agentSpecFilesetName,
  bindDefaultModel,
  parseAgentConfig,
} from '@studio/routes/agents/AgentsListRoute/NewAgentModal/utils';
import { type UseMutationOptions, useMutation } from '@tanstack/react-query';
import { AxiosError } from 'axios';

export type RepositoryStorage = GithubStorageConfig | GitStorageConfig;

export interface CreateAgentFromRepositoryParams {
  workspace: string;
  name: string;
  storage: RepositoryStorage;
  /** How the repository is named in the fileset description and error text. */
  sourceLabel: string;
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
  configPath: string
): Promise<RegisterAgentRequestConfig> => {
  let text: string;
  try {
    text = await (await filesDownloadFile(workspace, filesetName, configPath)).text();
  } catch (error) {
    if (isNotFoundError(error)) {
      throw new Error(`There is no ${configPath} in ${sourceLabel}. ${AGENT_CONFIG_RULE}`, {
        cause: error,
      });
    }
    throw await readFailure(configPath, sourceLabel, error);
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
