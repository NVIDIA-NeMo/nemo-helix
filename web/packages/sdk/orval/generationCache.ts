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

export interface ServiceExpectation {
  /** Hash of everything the service's output is generated from. */
  readonly hash: string;
  /** Files or directories, relative to the service's output directory, that generation always writes. */
  readonly outputs: readonly string[];
}

export interface GenerationPlan {
  /** Service paths whose output is missing or was built from different inputs. */
  stale: string[];
  /** Generated service directories that no configured service owns any more. */
  orphaned: string[];
}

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

  // Only directories with a sentinel are service output; capabilities, fetchers and
  // schema-extensions are shared and rebuilt by their own steps.
  const orphaned = fs.existsSync(generatedDir)
    ? fs
        .readdirSync(generatedDir, { withFileTypes: true })
        .filter((entry) => entry.isDirectory() && !(entry.name in expected))
        .filter((entry) => fs.existsSync(path.join(generatedDir, entry.name, SENTINEL)))
        .map((entry) => entry.name)
    : [];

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
