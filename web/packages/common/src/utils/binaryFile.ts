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

const VIDEO_FILE_EXTENSIONS = new Set(['mp4', 'webm']);

export const BINARY_FILE_EXTENSIONS = new Set([
  ...IMAGE_FILE_EXTENSIONS,
  ...VIDEO_FILE_EXTENSIONS,
  'avi',
  'mkv',
  'mov',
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

export function isBinaryExtension(path: string): boolean {
  const ext = getExtension(path);
  return ext !== undefined && BINARY_FILE_EXTENSIONS.has(ext);
}

export function isImageExtension(path: string): boolean {
  const ext = getExtension(path);
  return ext !== undefined && IMAGE_FILE_EXTENSIONS.has(ext);
}

export function isVideoExtension(path: string): boolean {
  const ext = getExtension(path);
  return ext !== undefined && VIDEO_FILE_EXTENSIONS.has(ext);
}
