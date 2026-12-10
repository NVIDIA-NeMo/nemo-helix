// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Per-service freshness for the generated SDK tree.
 *
 * Each service's output (`generated/<path>/` and `generated/fetchers/<path>.ts`) carries its own
 * input hash, so a tree restored from an older cache only regenerates the services whose spec or
 * generator changed.
 */

import fs from 'fs';
import path from 'path';

export const SENTINEL = '.input-hash';

/** Directories under `generated/` that hold output shared by every service rather than one service's. */
const SHARED_DIRS: ReadonlySet<string> = new Set(['capabilities', 'fetchers', 'schema-extensions']);

export interface ServiceExpectation {
  /** Hash of everything the service's output is generated from. */
  readonly hash: string;
  /** Files or directories, relative to the service's output directory, that generation always writes. */
  readonly outputs: readonly string[];
}

export interface GenerationPlan {
  /** Service paths whose output is missing or was built from different inputs. */
  stale: string[];
  /** Service paths with a generated directory or fetcher that no configured service owns any more. */
  orphaned: string[];
}

/** Each service needs its own output directory, apart from the shared ones. */
export const assertDistinctServicePaths = (servicePaths: readonly string[]): void => {
  const seen = new Set<string>();
  for (const servicePath of servicePaths) {
    if (seen.has(servicePath) || SHARED_DIRS.has(servicePath)) {
      throw new Error(`SDK service output path "${servicePath}" is not unique`);
    }
    seen.add(servicePath);
  }
};

const fetcherFile = (generatedDir: string, servicePath: string): string =>
  path.join(generatedDir, 'fetchers', `${servicePath}.ts`);

const readSentinel = (dir: string): string | undefined => {
  const file = path.join(dir, SENTINEL);
  return fs.existsSync(file) ? fs.readFileSync(file, 'utf8').trim() : undefined;
};

/** A file, or a directory with at least one entry. */
export const hasOutput = (target: string): boolean => {
  if (!fs.existsSync(target)) {
    return false;
  }
  return !fs.statSync(target).isDirectory() || fs.readdirSync(target).length > 0;
};

const isFresh = (
  generatedDir: string,
  servicePath: string,
  expected: ServiceExpectation
): boolean => {
  const dir = path.join(generatedDir, servicePath);
  return (
    readSentinel(dir) === expected.hash &&
    expected.outputs.every((output) => hasOutput(path.join(dir, output))) &&
    fs.existsSync(fetcherFile(generatedDir, servicePath))
  );
};

const listEntries = (dir: string): fs.Dirent[] =>
  fs.existsSync(dir) ? fs.readdirSync(dir, { withFileTypes: true }) : [];

const listFiles = (dir: string): string[] =>
  fs.existsSync(dir)
    ? fs
        .readdirSync(dir, { withFileTypes: true })
        .flatMap((entry) =>
          entry.isDirectory() ? listFiles(path.join(dir, entry.name)) : [path.join(dir, entry.name)]
        )
    : [];

/**
 * Every file whose content can change the generated output of any service, given the SDK package
 * directory. It mirrors the CI cache key, so a tree restored from an older key is never reused
 * when that key would have changed for anything but a spec.
 */
export const listGeneratorSources = (sdkDir: string): string[] => {
  const webDir = path.resolve(sdkDir, '..', '..');
  const fixed = [
    path.join(webDir, '..', '.nvmrc'),
    path.join(webDir, 'pnpm-lock.yaml'),
    path.join(webDir, '.prettierrc.js'),
    path.join(sdkDir, 'orval.config.ts'),
    path.join(sdkDir, 'generateAll.ts'),
    path.join(sdkDir, 'package.json'),
    // Orval reads compilerOptions such as allowImportingTsExtensions to choose import specifiers.
    path.join(sdkDir, 'tsconfig.json'),
    path.join(sdkDir, 'src', 'capabilities', 'types.ts'),
    path.join(sdkDir, 'src', 'utils', 'streamFetch.ts'),
  ];
  const orval = listFiles(path.join(sdkDir, 'orval')).filter((file) => !file.endsWith('.test.ts'));
  return [...fixed.filter((file) => fs.existsSync(file)), ...orval].sort();
};

/** Decide which services to regenerate, given each configured service path's expected hash. */
export const planGeneration = (
  generatedDir: string,
  expected: Record<string, ServiceExpectation>,
  force = false
): GenerationPlan => {
  const stale = Object.entries(expected)
    .filter(([servicePath, service]) => force || !isFresh(generatedDir, servicePath, service))
    .map(([servicePath]) => servicePath);

  // Every directory apart from the shared ones is a service's output, including trees written before
  // per-service sentinels existed. Fetchers are checked on their own: either can outlive the other.
  const serviceDirs = listEntries(generatedDir)
    .filter((entry) => entry.isDirectory() && !SHARED_DIRS.has(entry.name))
    .map((entry) => entry.name);
  const fetchers = listEntries(path.join(generatedDir, 'fetchers'))
    .filter((entry) => entry.isFile() && entry.name.endsWith('.ts'))
    .map((entry) => entry.name.slice(0, -'.ts'.length));
  const orphaned = [...new Set([...serviceDirs, ...fetchers])]
    .filter((servicePath) => !(servicePath in expected))
    .sort();

  return { stale, orphaned };
};

/** Delete a service's output so regeneration cannot leave files from older inputs behind. */
export const clearServiceOutput = (generatedDir: string, servicePath: string): void => {
  fs.rmSync(path.join(generatedDir, servicePath), { recursive: true, force: true });
  fs.rmSync(fetcherFile(generatedDir, servicePath), { force: true });
};

export const markServiceFresh = (generatedDir: string, servicePath: string, hash: string): void => {
  const dir = path.join(generatedDir, servicePath);
  fs.mkdirSync(dir, { recursive: true });
  fs.writeFileSync(path.join(dir, SENTINEL), hash);
};
