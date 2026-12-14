// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { FABRIC_CONFIG_FORMAT } from '@nemo/common/src/utils/agents';
import { agentsRegisterAgent } from '@nemo/sdk/generated/agents/agents';
import type { Agent } from '@nemo/sdk/generated/agents/schema/Agent';
import { filesCreateFileset } from '@nemo/sdk/generated/platform/files';
import { AgentSource, agentSourceLabels } from '@studio/api/agents/agentSource';
import { claimFileset, rollbackFileset } from '@studio/api/agents/agentSpecFileset';
import { uploadFilesetEntries } from '@studio/api/files/uploadFilesetEntries';
import type { UploadAgentEntry } from '@studio/routes/agents/AgentsListRoute/NewAgentModal/type';
import {
  agentSpecFilesetName,
  bindDefaultModel,
  parseAgentConfig,
} from '@studio/routes/agents/AgentsListRoute/NewAgentModal/utils';
import { type UseMutationOptions, useMutation } from '@tanstack/react-query';

export interface CreateAgentFromUploadParams {
  workspace: string;
  name: string;
  entries: UploadAgentEntry[];
  /** The entry holding the agent config, which may have any name. */
  configPath: string;
  defaultModel?: string;
  replaceOrphanedFileset?: boolean;
}

// Files first: the fileset reserves the name, and a create-time validation that needs a
// base_dir can only see files that are already uploaded. Creating it outside the try keeps
// rollback to what this call created.
export const createAgentFromUpload = async ({
  workspace,
  name,
  entries,
  configPath,
  defaultModel,
  replaceOrphanedFileset = false,
}: CreateAgentFromUploadParams): Promise<Agent> => {
  const filesetName = agentSpecFilesetName(name);

  const configEntry = entries.find((entry) => entry.path === configPath);
  if (!configEntry) {
    throw new Error(`No ${configPath} in the selected files.`);
  }
  const config = bindDefaultModel(
    parseAgentConfig(await configEntry.file.text(), configPath),
    defaultModel
  );

  await claimFileset(workspace, name, filesetName, replaceOrphanedFileset);

  await filesCreateFileset(workspace, {
    name: filesetName,
    description: `Agent spec for ${name}`,
  });

  try {
    await uploadFilesetEntries(workspace, filesetName, entries);

    return await agentsRegisterAgent(workspace, {
      name,
      description: typeof config.description === 'string' ? config.description : '',
      config,
      config_format: FABRIC_CONFIG_FORMAT,
      labels: agentSourceLabels(AgentSource.Upload),
    });
  } catch (error) {
    await rollbackFileset(workspace, filesetName);
    throw error;
  }
};

export type UseCreateAgentFromUploadOptions = Omit<
  UseMutationOptions<Agent, Error, CreateAgentFromUploadParams>,
  'mutationFn'
>;

export const useCreateAgentFromUpload = (options?: UseCreateAgentFromUploadOptions) =>
  useMutation({ ...options, mutationFn: createAgentFromUpload });
