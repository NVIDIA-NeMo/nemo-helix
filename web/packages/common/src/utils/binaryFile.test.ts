// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  isBinaryExtension,
  isImageExtension,
  isVideoExtension,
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
  it.each(['episode_00.mp4', 'folder/EPISODE.MP4', 'episode.webm'])(
    'previews %s as video and prevents text decoding',
    (path) => {
      expect(isVideoExtension(path)).toBe(true);
      expect(isBinaryExtension(path)).toBe(true);
    }
  );

  it.each(['episode.avi', 'episode.mkv', 'episode.mov'])(
    'keeps unsupported container %s out of the text viewer',
    (path) => {
      expect(isVideoExtension(path)).toBe(false);
      expect(isBinaryExtension(path)).toBe(true);
    }
  );
});
