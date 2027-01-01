// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * We prefix the column id with "data-view-column-" to avoid conflicts with other ids. You can also
 * use this function to get the original id from the prefixed id.
 *
 * @param id - The id to get the header id for
 * @param fromColumnId - If true, the id is a column id and we should return the original id
 * @returns The header id
 */
export function getHeaderId(id: string, fromColumnId = false) {
  if (fromColumnId) {
    return id.replace('data-view-column-', '');
  }
  return `data-view-column-${id}`;
}
