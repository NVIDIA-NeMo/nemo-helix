// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

// Each browser words a failed dynamic import differently; Vite adds its own for CSS.
const DYNAMIC_IMPORT_ERROR_PATTERNS: readonly RegExp[] = [
  /Failed to fetch dynamically imported module/i, // Chromium
  /error loading dynamically imported module/i, // Firefox
  /Importing a module script failed/i, // Safari
  /Unable to preload CSS/i, // Vite's preload helper
];

/**
 * Whether *error* is a browser's report that a lazily loaded JS or CSS file failed to load. After
 * a Studio upgrade, a tab still running the old build gets this for any page it has not loaded yet,
 * because the old files are gone. A network failure looks the same.
 */
export const isDynamicImportError = (error: unknown): boolean =>
  error instanceof Error &&
  DYNAMIC_IMPORT_ERROR_PATTERNS.some((pattern) => pattern.test(error.message));
