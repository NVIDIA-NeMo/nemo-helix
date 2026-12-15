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

const AUDIO_MIME_TYPES = new Map([
  ['mp3', 'audio/mpeg'],
  ['wav', 'audio/wav'],
  ['m4a', 'audio/mp4'],
  ['aac', 'audio/aac'],
  ['ogg', 'audio/ogg'],
  ['oga', 'audio/ogg'],
  ['opus', 'audio/ogg; codecs=opus'],
  ['flac', 'audio/flac'],
  ['weba', 'audio/webm'],
]);

const UNSUPPORTED_AUDIO_EXTENSIONS = new Set(['aif', 'aiff', 'wma', 'amr', 'mid', 'midi']);

export const BINARY_FILE_EXTENSIONS = new Set([
  ...IMAGE_FILE_EXTENSIONS,
  ...VIDEO_MIME_TYPES.keys(),
  ...AUDIO_MIME_TYPES.keys(),
  ...UNSUPPORTED_AUDIO_EXTENSIONS,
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

export function getAudioMimeType(path: string, contentType?: string): string | null | undefined {
  const extension = getExtension(path) ?? '';
  if (UNSUPPORTED_AUDIO_EXTENSIONS.has(extension)) {
    return null;
  }
  const mimeType = contentType?.trim();
  const mediaType = mimeType?.split(';')[0]?.trim().toLowerCase();
  if (mediaType?.startsWith('audio/')) {
    return mimeType;
  }
  if (mediaType && mediaType !== 'application/octet-stream') {
    return undefined;
  }
  return AUDIO_MIME_TYPES.get(extension);
}
