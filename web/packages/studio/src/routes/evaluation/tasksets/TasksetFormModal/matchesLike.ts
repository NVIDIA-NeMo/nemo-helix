// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

const findPart = (part: string, text: string, from: number) => {
  const chars = part.split('');
  for (let at = from; at + part.length <= text.length; at++) {
    if (chars.every((char, i) => char === '_' || char === text[at + i])) {
      return at;
    }
  }
  return -1;
};

export const matchesLike = (term: string, value: string) => {
  const text = value.toLowerCase();
  let from = 0;
  return term
    .trim()
    .toLowerCase()
    .split('%')
    .every((part) => {
      const at = findPart(part, text, from);
      from = at + part.length;
      return at >= 0;
    });
};
