// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Deployment settings for the Studio UI.
 *
 * The Studio service writes them into index.html at startup as
 * `<script type="application/json" id="studio-runtime-config">`, keyed by the
 * same `VITE_*` names the build env uses (see
 * services/studio/src/nhx/studio/env_mappings.py). A setting present there
 * wins; otherwise the value comes from the build env (`import.meta.env`),
 * which is how local development and tests configure the app.
 *
 * This package is the only place that reads `import.meta.env`; lint rejects it
 * in `common` and `studio`. Read deployment settings with `readEnv`, and add an
 * explicit helper here (like `readBaseUrl`) for any build-only value Vite sets,
 * such as `MODE` or `DEV`. A direct read only ever sees the build env, so it
 * would ignore the deployment.
 *
 * Web workers have no `document`, so they can't read the element. Whatever
 * starts a worker passes `getRuntimeConfig()` in its message, and the worker
 * calls `setRuntimeConfig` before using the SDK.
 */

/** id of the element the Studio service writes the runtime config into. */
export const RUNTIME_CONFIG_ELEMENT_ID = 'studio-runtime-config';

export type EnvValues = Record<string, string | undefined>;

/** Parses the runtime config element's text; anything but a JSON object of strings is ignored. */
export const parseRuntimeConfig = (text: string | null | undefined): Record<string, string> => {
  if (!text) {
    return {};
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch {
    console.warn(`Ignoring malformed #${RUNTIME_CONFIG_ELEMENT_ID} element`);
    return {};
  }
  if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) {
    return {};
  }
  return Object.fromEntries(
    Object.entries(parsed).filter(
      (entry): entry is [string, string] => typeof entry[1] === 'string'
    )
  );
};

let pageRuntimeConfig: Record<string, string> | undefined;
let workerRuntimeConfig: Record<string, string> | undefined;

const getPageRuntimeConfig = (): Readonly<Record<string, string>> => {
  pageRuntimeConfig ??=
    typeof document === 'undefined'
      ? {}
      : parseRuntimeConfig(document.getElementById(RUNTIME_CONFIG_ELEMENT_ID)?.textContent);
  return pageRuntimeConfig;
};

export const getRuntimeConfig = (): Readonly<Record<string, string>> =>
  workerRuntimeConfig ?? getPageRuntimeConfig();

/** Installs the settings sent to a web worker by the page that started it. */
export const setRuntimeConfig = (config: Readonly<Record<string, string>>): void => {
  workerRuntimeConfig = { ...config };
};

/** Forgets the cached runtime settings so the next read sees the current page. For tests. */
export const resetRuntimeConfig = (): void => {
  pageRuntimeConfig = undefined;
  workerRuntimeConfig = undefined;
};

/** Reads a setting from the page or its build environment. */
export const readPageEnv = (key: string): string | undefined => {
  const config = getPageRuntimeConfig();
  return Object.hasOwn(config, key) ? config[key] : (import.meta.env as EnvValues)[key];
};

/** A setting's value: the deployment's when it sets one, else the build env's. */
export const readEnv = (key: string): string | undefined => {
  const config = getRuntimeConfig();
  if (Object.hasOwn(config, key)) {
    return config[key];
  }
  return (import.meta.env as EnvValues)[key];
};

/** The path the app is served under (Vite's `base`, e.g. `/studio/`). Fixed at build time. */
export const readBaseUrl = (): string => import.meta.env.BASE_URL;

/** The mode Vite built or is running the app in (`development`, `production` or `test`). */
export const readMode = (): string => import.meta.env.MODE;

/** Every setting at once, for code that parses many (such as feature flags). */
export const readAllEnv = (): EnvValues => ({
  ...(import.meta.env as EnvValues),
  ...getRuntimeConfig(),
});
