// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { sanitizeEntityName, toValidEntityName } from '@nemo/common/src/utils/entityName';
import { deployOnCreateFormSchema } from '@studio/api/agents/useDeployOnCreate';
import type { NewAgentTab } from '@studio/routes/agents/AgentsListRoute/NewAgentModal/type';
import { z } from 'zod';

export const AGENT_CONFIG_FILENAME = 'agent.yaml';

export const NEW_AGENT_TABS = ['upload', 'git', 'imported-traces', 'coding-agent-prompt'] as const;

export const isNewAgentTab = (value: string | null): value is NewAgentTab =>
  NEW_AGENT_TABS.some((tab) => tab === value);

// Fileset custom field naming the directory that holds agent.yaml; matches AGENT_SPEC_DIR_FIELD in the agents plugin.
export const AGENT_SPEC_DIR_FIELD = 'agent_spec_dir';

// Container staging skips this file, so its bytes never reach a deployment.
export const AGENT_SPEC_FILENAME = 'AGENT-SPEC.md';

export const AGENT_ETHOS_FILE = 'ETHOS.md';

// Mirrors MAX_AGENT_SPEC_STAGED_BYTES / _FILES; the platform only enforces them at deploy.
export const MAX_AGENT_SPEC_BYTES = 900_000;
export const MAX_AGENT_SPEC_FILES = 500;

// A directory picker hands over every descendant, so a mistaken pick can arrive with
// hundreds of thousands of entries. Reject on the raw count before mapping, filtering or
// sorting any of them — the ignore list cannot be applied without touching every entry.
export const MAX_PICKED_FILES = 1_000;

// Each read costs at least two GitHub API requests; without a token GitHub allows 60 an hour.
export const MAX_DISCOVERED_CONFIG_READS = 8;

export const IGNORED_DIRECTORIES = new Set([
  '__pycache__',
  '.git',
  '.venv',
  'venv',
  'node_modules',
  '.mypy_cache',
  '.pytest_cache',
  '.ruff_cache',
  '.idea',
  '.vscode',
]);

export const IGNORED_FILENAMES = new Set(['.DS_Store', 'Thumbs.db']);

export const IGNORED_EXTENSIONS = ['.pyc', '.pyo', '.pyd', '.so', '.dylib', '.dll'];

export const agentNameSchema = z
  .string()
  .superRefine((value, ctx) => {
    if (sanitizeEntityName(value) === undefined) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        message: value
          ? 'Name must start with a letter and be at least 2 characters.'
          : 'Name is required.',
      });
    }
  })
  .transform((value) => toValidEntityName(value, value));

export const uploadAgentFormSchema = z
  .object({
    name: agentNameSchema,
    repoUrl: z.string().trim().default(''),
    secretKey: z.string().default(''),
    sshKeySecret: z.string().default(''),
    defaultModel: z.string().default(''),
  })
  .merge(deployOnCreateFormSchema);

export const UPLOAD_AGENT_FORM_DEFAULTS = {
  name: '',
  ...uploadAgentFormSchema.omit({ name: true }).parse({}),
};

export interface RepositoryExample {
  label: string;
  value: string;
}

/** Shown in the Repository field's info popover. */
export const GITHUB_REPOSITORY_EXAMPLES: readonly RepositoryExample[] = [
  { label: 'GitHub repository', value: 'github.com/acme/agents' },
  { label: 'GitHub branch and directory', value: 'github.com/acme/agents@main#agents/support' },
];

export const SSH_REPOSITORY_EXAMPLES: readonly RepositoryExample[] = [
  { label: 'SSH remote', value: 'git@gitlab.example.com:acme/agents.git' },
  {
    label: 'SSH on a custom port, with a branch',
    value: 'ssh://git@gitlab.example.com:2222/acme/agents.git@release/1.0',
  },
  {
    label: 'SSH with a tag and directory',
    value: 'git@gitlab.example.com:acme/agents.git@v2.1#agents/support',
  },
];
