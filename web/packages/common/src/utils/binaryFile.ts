// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

export const IMAGE_FILE_EXTENSIONS = new Set([
  'avif',
  'bmp',
  'gif',
  'ico',
  'jpeg',
  'jpg',
  'png',
  'svg',
  'webp',
]);

// A fast path, not a registry: callers still detect binary content behind other extensions.
export const BINARY_FILE_EXTENSIONS = new Set([
  ...IMAGE_FILE_EXTENSIONS,
  'zip',
  'tar',
  'gz',
  'pt',
  'pth',
  'safetensors',
  'pkl',
  'bin',
  'npy',
  'npz',
  'h5',
  'pdf',
]);

function getExtension(path: string): string | undefined {
  return path.split('.').at(-1)?.toLowerCase();
}

/** True when the file path has an extension in the known-binary blocklist. */
export function isBinaryExtension(path: string): boolean {
  const ext = getExtension(path);
  return ext !== undefined && BINARY_FILE_EXTENSIONS.has(ext);
}

/** True when the file path has an extension supported by the image preview. */
export function isImageExtension(path: string): boolean {
  const ext = getExtension(path);
  return ext !== undefined && IMAGE_FILE_EXTENSIONS.has(ext);
}
