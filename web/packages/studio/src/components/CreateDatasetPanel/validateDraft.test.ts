// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { createInitialState } from '@studio/components/CreateDatasetPanel/draft';
import { validateDraft } from '@studio/components/CreateDatasetPanel/validateDraft';

const entry = (path: string) => ({ path, file: new File(['x'], path.split('/').pop() ?? path) });

const draft = {
  ...createInitialState().drafts.upload,
  name: 'weights',
  looseFiles: [entry('config.json')],
  folderFiles: [entry('weights/config.json')],
};

const ctx = { workspace: 'default', nameTaken: false, noSecrets: false };

describe('validateDraft upload paths', () => {
  it('accepts a loose file and a folder file with the same name when the folder is kept', () => {
    expect(validateDraft('upload', draft, ctx).files).toBeUndefined();
  });

  it('rejects two files that land on the same path when the folder uploads to the root', () => {
    expect(validateDraft('upload', draft, { ...ctx, folderAtRoot: true }).files).toBe(
      'config.json is selected twice, as a file and inside the folder. Remove one of them.'
    );
  });
});
