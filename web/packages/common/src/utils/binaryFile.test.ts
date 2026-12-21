// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  isBinaryExtension,
  isImageExtension,
  getVideoMimeType,
} from '@nemo/common/src/utils/binaryFile';

describe('isImageExtension', () => {
  it.each(['preview.png', 'preview.JPG', 'preview.svg', 'preview.webp'])(
    'recognizes browser-supported image format %s',
    (path) => {
      expect(isImageExtension(path)).toBe(true);
    }
  );

  it('does not classify other binary files as images', () => {
    expect(isImageExtension('archive.zip')).toBe(false);
  });
});

describe('video classification', () => {
  it.each([
    ['episode_00.mp4', 'video/mp4'],
    ['folder/EPISODE.MP4', 'video/mp4'],
    ['episode.webm', 'video/webm'],
    ['episode.m4v', 'video/mp4'],
    ['episode.OGV', 'video/ogg'],
    ['episode.MOV', 'video/quicktime'],
  ])('previews %s as video and prevents text decoding', (path, mimeType) => {
    expect(getVideoMimeType(path)).toBe(mimeType);
    expect(isBinaryExtension(path)).toBe(true);
  });

  it.each(['mp4', 'mov', 'dir.with.dots/webm'])(
    'keeps extensionless file %s eligible for text preview',
    (path) => {
      expect(getVideoMimeType(path)).toBeUndefined();
      expect(isBinaryExtension(path)).toBe(false);
    }
  );

  it.each(['episode.avi', 'episode.mkv', 'episode.wmv', 'episode.flv'])(
    'keeps unsupported container %s out of the text viewer',
    (path) => {
      expect(getVideoMimeType(path)).toBeUndefined();
      expect(isBinaryExtension(path)).toBe(true);
    }
  );
});
