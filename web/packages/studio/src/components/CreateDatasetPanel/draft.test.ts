// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { createInitialState, draftEntries } from '@studio/components/CreateDatasetPanel/draft';

const entry = (path: string) => ({ path, file: new File(['x'], path.split('/').pop() ?? path) });

const uploadDraft = () => ({
  ...createInitialState().drafts.upload,
  looseFiles: [entry('README.md')],
  folderFiles: [entry('weights/config.json'), entry('weights/tokenizer/vocab.txt')],
});

describe('draftEntries', () => {
  it('keeps the picked folder in the paths by default', () => {
    expect(draftEntries(uploadDraft()).map((e) => e.path)).toEqual([
      'README.md',
      'weights/config.json',
      'weights/tokenizer/vocab.txt',
    ]);
  });

  it('drops only the picked folder with folderAtRoot', () => {
    expect(draftEntries(uploadDraft(), { folderAtRoot: true }).map((e) => e.path)).toEqual([
      'README.md',
      'config.json',
      'tokenizer/vocab.txt',
    ]);
  });
});
