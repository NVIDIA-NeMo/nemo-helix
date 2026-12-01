// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

export const FILE_PREVIEW_MAX_BYTES = 512 * 1024;

/** Null for a missing or malformed header, so a partial number like `123garbage` reads as unknown. */
export function parseContentLength(header: string | null): number | null {
  if (header === null || !/^\d+$/.test(header)) {
    return null;
  }
  const size = Number(header);
  if (!Number.isSafeInteger(size)) {
    return null;
  }
  return size;
}
