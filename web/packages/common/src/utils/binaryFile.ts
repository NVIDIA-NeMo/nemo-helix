// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

const IMAGE_FILE_EXTENSIONS = new Set([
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

const VIDEO_MIME_TYPES = new Map([
  ['mp4', 'video/mp4'],
  ['m4v', 'video/mp4'],
  ['webm', 'video/webm'],
  ['ogv', 'video/ogg'],
  ['mov', 'video/quicktime'],
]);

export const BINARY_FILE_EXTENSIONS = new Set([
  ...IMAGE_FILE_EXTENSIONS,
  ...VIDEO_MIME_TYPES.keys(),
  'avi',
  'mkv',
  'wmv',
  'flv',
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
  const dot = path.lastIndexOf('.');
  if (dot <= path.lastIndexOf('/')) {
    return undefined;
  }
  return path.slice(dot + 1).toLowerCase();
}

export function isBinaryExtension(path: string): boolean {
  const ext = getExtension(path);
  return ext !== undefined && BINARY_FILE_EXTENSIONS.has(ext);
}

export function isImageExtension(path: string): boolean {
  const ext = getExtension(path);
  return ext !== undefined && IMAGE_FILE_EXTENSIONS.has(ext);
}

export function getVideoMimeType(path: string): string | undefined {
  const ext = getExtension(path);
  return ext === undefined ? undefined : VIDEO_MIME_TYPES.get(ext);
}
