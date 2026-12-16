#!/usr/bin/env tsx
// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Generates types for all OpenAPI specs in the NeMo Helix repository.
 *
 * The generated tree under `./generated/` is gitignored. To keep `pnpm install`
 * cheap, this script writes content-hash sentinels after a successful run and
 * skips regeneration when the inputs haven't changed. Each service has its own
 * sentinel, so a tree restored from an older cache only regenerates the services
 * whose spec or generator changed. Pass `--force` to bypass.
 */

import crypto from 'crypto';
import { execSync } from 'child_process';
import fs from 'fs';
import os from 'os';
import path from 'path';
import { serviceConfigs } from './orval/constants';
import { COMPLETE_MARKER } from './orval/generate-schema-extensions';
import {
  assertDistinctServicePaths,
  clearServiceOutput,
  hasOutput,
  listGeneratorSources,
  markServiceFresh,
  planGeneration,
  type ServiceExpectation,
} from './orval/generationCache';

const FORCE = process.argv.includes('--force');
const GENERATED_DIR = path.join(__dirname, 'generated');
const CAPABILITIES_REGISTRY = path.join(GENERATED_DIR, 'capabilities', 'registry.ts');
const SCHEMA_EXTENSIONS_DIR = path.join(GENERATED_DIR, 'schema-extensions');
const ORVAL_DIR = path.join(__dirname, 'orval');
const MIN_SERVICE_PIPELINES = 4;
const MAX_PROCESSES_ENV = 'WEB_SDK_GEN_MAX_PROCESSES';
const MAX_PROCESSES_PATTERN = /^(\d+)(%)?$/;

const services = Object.keys(serviceConfigs) as Array<keyof typeof serviceConfigs>;
const USES_SCHEMA_EXTENSIONS = services.some(
  (service) => (serviceConfigs[service].schemaExtensions?.length ?? 0) > 0
);

const availableParallelism = (): number =>
  typeof os.availableParallelism === 'function' ? os.availableParallelism() : os.cpus().length;

const defaultMaxProcesses = (): number => {
  return Math.min(services.length, Math.max(MIN_SERVICE_PIPELINES, availableParallelism()));
};

const maxProcesses = (): string => {
  const configured = process.env[MAX_PROCESSES_ENV]?.trim();
  if (configured) {
    const match = configured.match(MAX_PROCESSES_PATTERN);
    const value = match ? Number(match[1]) : Number.NaN;
    if (!match || value < 1) {
      throw new Error(
        `${MAX_PROCESSES_ENV} must be a positive count or percent, got "${configured}"`
      );
    }

    const configuredProcesses = match[2]
      ? Math.round((availableParallelism() * value) / 100)
      : value;
    return String(Math.min(services.length, Math.max(1, configuredProcesses)));
  }
  return String(defaultMaxProcesses());
};

interface GenerationConfig {
  service: string;
  zod?: boolean;
}

const generationConfigs: GenerationConfig[] = [
  ...services.map((service) => ({ service, zod: serviceConfigs[service]?.zod })),
];

const generateCommands = (config: GenerationConfig) => {
  const { service, zod } = config;

  const baseCommand = `pnpm run gen:${service}`;
  if (zod) {
    return `${baseCommand} && pnpm run gen:${service}-zod`;
  }
  return baseCommand;
};

const readOrvalVersion = (): string => {
  try {
    const orvalPkg = JSON.parse(
      fs.readFileSync(path.join(__dirname, 'node_modules', 'orval', 'package.json'), 'utf8')
    );
    return String(orvalPkg.version ?? 'unknown');
  } catch {
    return 'unknown';
  }
};

/**
 * Hash the inputs every service shares: the orval version and every generator
 * source file (see listGeneratorSources). Any of these changing invalidates
 * every service.
 */
const computeSharedHash = (): string => {
  const hash = crypto.createHash('sha256');
  hash.update(`orval:${readOrvalVersion()}\n`);
  for (const file of listGeneratorSources(__dirname)) {
    hash.update(`file:${path.relative(__dirname, file)}\n`);
    hash.update(fs.readFileSync(file));
    hash.update('\n');
  }
  return hash.digest('hex');
};

/**
 * Each service's expected state, keyed by output path: a hash of the shared hash plus its spec,
 * and the outputs its generation always writes.
 */
const computeServiceExpectations = (sharedHash: string): Record<string, ServiceExpectation> => {
  assertDistinctServicePaths(generationConfigs.map(({ service }) => serviceConfigs[service].path));
  return Object.fromEntries(
    generationConfigs.map(({ service }) => {
      const config = serviceConfigs[service];
      const hash = crypto.createHash('sha256');
      hash.update(`shared:${sharedHash}\nservice:${service}\n`);
      if (config.url.startsWith('http')) {
        // Remote specs aren't cacheable here; including the URL still lets the
        // hash invalidate when the URL itself changes.
        hash.update(`url:${config.url}\n`);
      } else {
        hash.update(fs.readFileSync(path.resolve(ORVAL_DIR, config.url)));
      }
      const outputs = ['index.ts', 'schema', ...(config.zod ? ['zod'] : [])];
      return [config.path, { hash: hash.digest('hex'), outputs }];
    })
  );
};

const main = async () => {
  const expectations = computeServiceExpectations(computeSharedHash());
  const { stale, orphaned } = planGeneration(GENERATED_DIR, expectations, FORCE);
  // Shared outputs: a service's own pipeline writes these, so a fresh service doesn't rebuild them.
  const missingSchemaExtensions = () =>
    USES_SCHEMA_EXTENSIONS && !fs.existsSync(path.join(SCHEMA_EXTENSIONS_DIR, COMPLETE_MARKER));

  if (
    stale.length === 0 &&
    orphaned.length === 0 &&
    hasOutput(CAPABILITIES_REGISTRY) &&
    !missingSchemaExtensions()
  ) {
    console.log('✓ SDK is up to date (input hashes match). Skipping generation.');
    console.log('  Pass --force to regenerate anyway.');
    return;
  }

  // The schema-extension modules merge every opted-in service, and their generator never deletes a
  // module it no longer writes. Rebuild them from scratch whenever anything is regenerated.
  fs.rmSync(SCHEMA_EXTENSIONS_DIR, { recursive: true, force: true });

  for (const servicePath of orphaned) {
    console.log(`🧹 Removing output of unconfigured service: ${servicePath}`);
    clearServiceOutput(GENERATED_DIR, servicePath);
  }

  if (FORCE) {
    console.log('🔁 --force passed; regenerating regardless of input hash.\n');
  } else {
    const reused = generationConfigs.length - stale.length;
    console.log(
      `🚀 Inputs changed (or no cached hash). Regenerating ${stale.length} service(s), reusing ${reused}...\n`
    );
  }

  const staleConfigs = generationConfigs.filter(({ service }) =>
    stale.includes(serviceConfigs[service].path)
  );
  for (const servicePath of stale) {
    clearServiceOutput(GENERATED_DIR, servicePath);
  }

  try {
    if (staleConfigs.length > 0) {
      const commands = staleConfigs.map(generateCommands);
      const serviceNames = staleConfigs.map((config) => config.service);
      const maxServicePipelines = maxProcesses();
      const colors = [
        'red',
        'blue',
        'green',
        'yellow',
        'magenta',
        'cyan',
        'purple',
        'white',
        'gray',
      ];

      const concurrentlyArgs = [
        '--max-processes',
        maxServicePipelines,
        '--names',
        serviceNames.join(','),
        '-c',
        colors.slice(0, serviceNames.length).join(','),
        ...commands.map((cmd) => `"${cmd}"`),
      ];

      const concurrentlyCommand = `pnpm exec concurrently ${concurrentlyArgs.join(' ')}`;

      console.log(`Executing commands in parallel (max ${maxServicePipelines} service pipelines):`);
      commands.forEach((cmd, index) => {
        console.log(`  ${index + 1}. ${cmd}`);
      });
      console.log('');

      execSync(concurrentlyCommand, { stdio: 'inherit' });
    }
    if (missingSchemaExtensions()) {
      console.log('\n🧩 Generating schema extension modules...');
      execSync('pnpm run gen:schema-extensions', { stdio: 'inherit' });
    }
    console.log('\n🧰 Generating LLM capability registry...');
    execSync('pnpm run gen:capabilities', { stdio: 'inherit' });
    for (const servicePath of stale) {
      markServiceFresh(GENERATED_DIR, servicePath, expectations[servicePath].hash);
    }
    console.log('\n🎉 All type generation completed successfully!');
  } catch {
    console.error('\n💥 Some type generation failed. Check the output above for details.');
    process.exit(1);
  }
};

main().catch((error) => {
  console.error('💥 Fatal error during type generation:', error);
  process.exit(1);
});
