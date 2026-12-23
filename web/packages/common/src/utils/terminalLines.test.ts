// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { toTerminalLines } from '@nemo/common/src/utils/terminalLines';

describe('toTerminalLines', () => {
  it('splits text into one line per row and drops trailing blank lines', () => {
    expect(toTerminalLines('one\r\ntwo\n\nthree\n\n', 'output')).toEqual([
      { kind: 'output', text: 'one' },
      { kind: 'output', text: 'two' },
      { kind: 'output', text: '' },
      { kind: 'output', text: 'three' },
    ]);
  });

  it('returns no lines for empty text', () => {
    expect(toTerminalLines('\n', 'danger')).toEqual([]);
  });
});
