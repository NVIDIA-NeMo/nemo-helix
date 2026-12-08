// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { isBadRequestError, isUnprocessableEntityError } from '@nemo/common/src/api/common/utils';
import { FABRIC_CONFIG_FORMAT } from '@nemo/common/src/utils/agents';
import type { RegisterAgentRequestConfig } from '@nemo/sdk/generated/agents/schema/RegisterAgentRequestConfig';
import {
  AGENT_CONFIG_FILENAME,
  AGENT_SPEC_FILENAME,
  IGNORED_DIRECTORIES,
  IGNORED_EXTENSIONS,
  IGNORED_FILENAMES,
  MAX_AGENT_SPEC_BYTES,
  MAX_AGENT_SPEC_FILES,
  MAX_PICKED_FILES,
} from '@studio/routes/agents/AgentsListRoute/NewAgentModal/const';
import type {
  PickedFile,
  UploadAgentEntry,
} from '@studio/routes/agents/AgentsListRoute/NewAgentModal/type';
import YAML from 'yaml';

/**
 * Convention only — the Agent entity stores no reference to it. Must match
 * `ethos_fileset_name` in the agents plugin, which is what deployments stage from.
 */
export const agentSpecFilesetName = (agentName: string): string => `${agentName}-ethos`;

const AGENT_CONFIG_SUFFIX = `/${AGENT_CONFIG_FILENAME}`;

/** The directory holding the agent.yaml at *path* (`''` for the root), or undefined if it is another file. */
export const agentDirectoryOf = (path: string): string | undefined => {
  if (path === AGENT_CONFIG_FILENAME) {
    return '';
  }
  return path.endsWith(AGENT_CONFIG_SUFFIX)
    ? path.slice(0, -AGENT_CONFIG_SUFFIX.length)
    : undefined;
};

export const retryCannotHelp = (error: unknown): boolean =>
  isBadRequestError(error) || isUnprocessableEntityError(error);

export const tooManyPickedFiles = (pickedCount: number): string | undefined =>
  pickedCount > MAX_PICKED_FILES
    ? `That selection holds ${pickedCount.toLocaleString()} files, far more than an agent should. Select the agent's own files, or the directory holding them.`
    : undefined;

export const isIgnoredPath = (path: string): boolean => {
  const segments = path.split('/');
  if (segments.some((segment) => IGNORED_DIRECTORIES.has(segment))) {
    return true;
  }

  const filename = segments[segments.length - 1] ?? '';
  if (IGNORED_FILENAMES.has(filename)) {
    return true;
  }

  return IGNORED_EXTENSIONS.some((extension) => filename.endsWith(extension));
};

export const pathCollator = new Intl.Collator();

/** The one directory a whole selection sits under, or empty when it does not sit under one. */
export const selectionRootName = (picked: PickedFile[]): string => {
  const first = picked[0]?.relativePath ?? '';
  if (!first.includes('/')) {
    return '';
  }

  const root = first.split('/')[0] ?? '';
  return picked.every(({ relativePath }) => relativePath.startsWith(`${root}/`)) ? root : '';
};

/** The fileset holds the agent's own files, so a whole selection's shared root directory is stripped from every path. */
export const collectAgentEntries = (picked: PickedFile[]): UploadAgentEntry[] => {
  const root = selectionRootName(picked);
  const entries: UploadAgentEntry[] = [];

  for (const { file, relativePath } of picked) {
    const path = (root ? relativePath.split('/').slice(1).join('/') : relativePath) || file.name;
    if (!path || isIgnoredPath(path)) {
      continue;
    }
    entries.push({ path, file });
  }

  return entries.sort((left, right) => pathCollator.compare(left.path, right.path));
};

/** A directory picker reports the path on the File itself; a drop does not. */
export const pickedFromFileList = (files: File[]): PickedFile[] =>
  files.map((file) => ({ file, relativePath: file.webkitRelativePath || file.name }));

/**
 * Walk dropped directories into files.
 *
 * `dataTransfer.files` flattens a dropped folder to a useless zero-byte entry, so the
 * directory has to be traversed through `webkitGetAsEntry`. Paths are built during the
 * walk because a File produced this way has an empty `webkitRelativePath`.
 *
 * Traversal stops once the ceiling is passed: a mistaken drop of a large tree is the
 * same hazard as the equivalent pick, and here the reading is ours to abandon.
 */
export const pickedFromDataTransfer = async (items: DataTransferItem[]): Promise<PickedFile[]> => {
  const roots = items
    .map((item) => (item.kind === 'file' ? item.webkitGetAsEntry() : null))
    .filter((entry): entry is FileSystemEntry => entry !== null);

  const picked: PickedFile[] = [];
  const pending: FileSystemEntry[] = [...roots];

  while (pending.length > 0 && picked.length <= MAX_PICKED_FILES) {
    const entry = pending.shift();
    if (!entry) {
      break;
    }

    if (entry.isFile) {
      const file = await readEntryFile(entry as FileSystemFileEntry);
      if (file) {
        picked.push({ file, relativePath: entry.fullPath.replace(/^\//, '') });
      }
      continue;
    }

    if (entry.isDirectory) {
      if (isIgnoredPath(entry.name)) {
        continue;
      }
      pending.push(...(await readDirectoryEntries(entry as FileSystemDirectoryEntry)));
    }
  }

  return picked;
};

const readEntryFile = (entry: FileSystemFileEntry): Promise<File | undefined> =>
  new Promise((resolve) => entry.file(resolve, () => resolve(undefined)));

const readDirectoryEntries = async (
  directory: FileSystemDirectoryEntry
): Promise<FileSystemEntry[]> => {
  const reader = directory.createReader();
  const all: FileSystemEntry[] = [];

  // readEntries yields a batch at a time and signals completion with an empty batch.
  for (;;) {
    const batch = await new Promise<FileSystemEntry[]>((resolve) =>
      reader.readEntries(resolve, () => resolve([]))
    );
    if (batch.length === 0) {
      return all;
    }
    all.push(...batch);
    if (all.length > MAX_PICKED_FILES) {
      return all;
    }
  }
};

export const totalEntryBytes = (entries: UploadAgentEntry[]): number =>
  entries.reduce((total, entry) => total + entry.file.size, 0);

export const validateAgentEntries = (entries: UploadAgentEntry[]): string | undefined => {
  if (entries.length === 0) {
    return 'That selection has no uploadable files.';
  }

  // Two directories dropped at once merge, and a path they share would upload twice.
  const seen = new Set<string>();
  for (const { path } of entries) {
    if (seen.has(path)) {
      return `That selection holds more than one ${path}. Select the files for a single agent.`;
    }
    seen.add(path);
  }

  if (entries.length > MAX_AGENT_SPEC_FILES) {
    return `That selection holds ${entries.length} files; the limit is ${MAX_AGENT_SPEC_FILES}. Select only the agent's own files.`;
  }

  const bytes = totalEntryBytes(entries);
  if (bytes > MAX_AGENT_SPEC_BYTES) {
    return `That selection is ${Math.round(bytes / 1000)} KB; the limit is ${Math.round(MAX_AGENT_SPEC_BYTES / 1000)} KB. Select only the agent's own files.`;
  }

  return undefined;
};

// Container deployments read every staged file as text and fail on a decode error.
export const findNonUtf8Path = async (entries: UploadAgentEntry[]): Promise<string | undefined> => {
  const decoder = new TextDecoder('utf-8', { fatal: true });

  const offenders = await Promise.all(
    entries.map(async (entry) => {
      if (entry.path.split('/').pop() === AGENT_SPEC_FILENAME) {
        return undefined;
      }
      try {
        decoder.decode(await entry.file.arrayBuffer());
        return undefined;
      } catch {
        return entry.path;
      }
    })
  );

  return offenders.find((path) => path !== undefined);
};

export class AgentConfigParseError extends Error {}

export const parseAgentConfig = (
  text: string,
  filename: string = AGENT_CONFIG_FILENAME
): RegisterAgentRequestConfig => {
  let parsed: unknown;
  try {
    parsed = YAML.parse(text);
  } catch (error) {
    throw new AgentConfigParseError(`${filename} is not valid YAML: ${(error as Error).message}`);
  }

  if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) {
    throw new AgentConfigParseError(`${filename} must contain a YAML mapping.`);
  }

  const config = parsed as RegisterAgentRequestConfig;
  const configFormat = config.config_format;
  if (configFormat !== FABRIC_CONFIG_FORMAT) {
    throw new AgentConfigParseError(
      `${filename} must set config_format: ${FABRIC_CONFIG_FORMAT}${
        typeof configFormat === 'string' ? ` (found ${configFormat})` : ''
      }.`
    );
  }

  return config;
};

const isTopLevelYaml = (path: string): boolean => !path.includes('/') && /\.ya?ml$/i.test(path);

/** The files that could hold the agent config, each read to decide by {@link findAgentConfig}. */
export const agentConfigCandidates = (paths: readonly string[]): string[] => {
  if (paths.includes(AGENT_CONFIG_FILENAME)) {
    return [AGENT_CONFIG_FILENAME];
  }
  return paths.filter(isTopLevelYaml);
};

export type AgentConfigMatch =
  | { kind: 'found'; path: string; config: RegisterAgentRequestConfig }
  | { kind: 'none' }
  | { kind: 'invalid'; path: string; problem: string }
  | { kind: 'not-config'; candidates: string[] }
  | { kind: 'ambiguous'; paths: string[] };

type ParsedCandidate =
  | { path: string; config: RegisterAgentRequestConfig }
  | { path: string; problem: string };

/**
 * Find the agent config among *paths*, relative to the directory being registered. Its filename
 * does not matter: registration sends the parsed config, and deployments write their own
 * `agent.yaml` from it.
 *
 * An `agent.yaml` is always the config. Otherwise any top-level YAML file can be: a lone one is
 * taken as is (so its parse error is the one shown), and among several, the one setting the
 * Fabric `config_format` wins. Only parse failures are judged here; a failed read rejects.
 */
export const findAgentConfig = async (
  paths: readonly string[],
  readText: (path: string) => Promise<string>
): Promise<AgentConfigMatch> => {
  const candidates = agentConfigCandidates(paths);
  if (candidates.length === 0) {
    return { kind: 'none' };
  }

  const parsed = await Promise.all(
    candidates.map(async (path): Promise<ParsedCandidate> => {
      try {
        return { path, config: parseAgentConfig(await readText(path), path) };
      } catch (error) {
        if (!(error instanceof AgentConfigParseError)) {
          throw error;
        }
        return { path, problem: error.message };
      }
    })
  );

  const [only] = parsed;
  if (parsed.length === 1 && only && 'problem' in only) {
    return { kind: 'invalid', path: only.path, problem: only.problem };
  }

  const configs = parsed.flatMap((result) => ('config' in result ? [result] : []));
  const [found] = configs;
  if (configs.length > 1) {
    return { kind: 'ambiguous', paths: configs.map((result) => result.path) };
  }
  if (!found) {
    return { kind: 'not-config', candidates };
  }
  return { kind: 'found', path: found.path, config: found.config };
};

export type AgentConfigResolution =
  | { ok: true; path: string; config: RegisterAgentRequestConfig }
  | { ok: false; error: string };

/** The selection's config uploads under its own name; see {@link findAgentConfig} for the rule. */
export const resolveAgentConfig = async (
  entries: UploadAgentEntry[]
): Promise<AgentConfigResolution> => {
  const match = await findAgentConfig(
    entries.map((entry) => entry.path),
    async (path) => {
      const entry = entries.find((candidate) => candidate.path === path);
      if (!entry) {
        throw new AgentConfigParseError(`Could not read ${path}.`);
      }
      try {
        return await entry.file.text();
      } catch (error) {
        throw new AgentConfigParseError((error as Error).message || `Could not read ${path}.`);
      }
    }
  );

  switch (match.kind) {
    case 'found':
      return { ok: true, path: match.path, config: match.config };
    case 'none':
      return {
        ok: false,
        error: `That selection has no agent config. Select a YAML file that sets config_format: ${FABRIC_CONFIG_FORMAT}, or a folder holding one at its top level.`,
      };
    case 'invalid':
      return { ok: false, error: match.problem };
    case 'ambiguous':
      return {
        ok: false,
        error: `That selection holds more than one agent config (${match.paths.join(', ')}). Select the files for a single agent.`,
      };
    case 'not-config':
      return {
        ok: false,
        error: `None of the top-level YAML files (${match.candidates.join(', ')}) is an agent config. An agent config sets config_format: ${FABRIC_CONFIG_FORMAT}.`,
      };
  }
};

export const agentNameFromConfig = (config: Record<string, unknown>): string | undefined =>
  typeof config.name === 'string' && config.name.trim() ? config.name.trim() : undefined;

export const DEFAULT_MODEL_PLACEHOLDER = '${NEMO_DEFAULT_MODEL}';

// Mirrors the CLI's expand_env_vars: `$$` escapes a literal dollar and is unescaped on substitution.
const DEFAULT_MODEL_REFERENCE = /\$(?:\{NEMO_DEFAULT_MODEL\}|NEMO_DEFAULT_MODEL(?![A-Za-z0-9_]))/g;
const ESCAPED_DOLLAR = '$$';

const mapConfigStrings = (value: unknown, map: (text: string) => string): unknown => {
  if (typeof value === 'string') {
    return map(value);
  }
  if (Array.isArray(value)) {
    return value.map((item) => mapConfigStrings(item, map));
  }
  if (typeof value === 'object' && value !== null) {
    return Object.fromEntries(
      Object.entries(value).map(([key, item]) => [key, mapConfigStrings(item, map)])
    );
  }
  return value;
};

export const containsDefaultModelPlaceholder = (value: unknown): boolean => {
  if (typeof value === 'string') {
    return value.split(ESCAPED_DOLLAR).some((part) => part.search(DEFAULT_MODEL_REFERENCE) !== -1);
  }
  if (Array.isArray(value)) {
    return value.some(containsDefaultModelPlaceholder);
  }
  if (typeof value === 'object' && value !== null) {
    return Object.values(value).some(containsDefaultModelPlaceholder);
  }
  return false;
};

export class DefaultModelRequiredError extends Error {
  constructor() {
    super('No default model is selected. Choose a model, then register again.');
  }
}

export const bindDefaultModel = (
  config: RegisterAgentRequestConfig,
  model: string | undefined
): RegisterAgentRequestConfig => {
  if (!containsDefaultModelPlaceholder(config)) {
    return config;
  }
  if (!model) {
    throw new DefaultModelRequiredError();
  }
  const bind = (text: string) =>
    text
      .split(ESCAPED_DOLLAR)
      .map((part) => part.replace(DEFAULT_MODEL_REFERENCE, () => model))
      .join('$');
  return Object.fromEntries(
    Object.entries(config).map(([key, value]) => [key, mapConfigStrings(value, bind)])
  );
};
