// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { FileSystemNode } from '@studio/components/FilesTable/utils';
import { useCallback, useEffect, useMemo, useState } from 'react';

const getItemId = (item: FileSystemNode) => [item.type, item.path].join('::');

export interface UseFileSelectionResult {
  selectedItems: FileSystemNode[];
  addSelectedItem: (item: FileSystemNode) => void;
  removeSelectedItem: (item: FileSystemNode) => void;
  clearSelectedItems: () => void;
  selectAllItems: () => void;
}

/**
 * Manages file/folder selection state
 * - Multi-select with add/remove
 * - Select all functionality
 * - Auto-clear on folder navigation or dataset change
 */
export function useFileSelection(
  availableItems: FileSystemNode[],
  currentFolder: string | undefined,
  datasetId: string
): UseFileSelectionResult {
  const [selectedKeys, setSelectedKeys] = useState<string[]>([]);
  const selectedItems = useMemo(() => {
    if (selectedKeys.length === 0) {
      return [];
    }
    const byKey = new Map(availableItems.map((item) => [getItemId(item), item]));
    return selectedKeys.flatMap((key) => byKey.get(key) ?? []);
  }, [availableItems, selectedKeys]);

  const addSelectedItem = useCallback((item: FileSystemNode) => {
    const key = getItemId(item);
    setSelectedKeys((prev) => (prev.includes(key) ? prev : [...prev, key]));
  }, []);

  const removeSelectedItem = useCallback((item: FileSystemNode) => {
    const key = getItemId(item);
    setSelectedKeys((prev) => prev.filter((selected) => selected !== key));
  }, []);

  const clearSelectedItems = useCallback(() => {
    setSelectedKeys([]);
  }, []);

  const selectAllItems = useCallback(() => {
    setSelectedKeys(availableItems.map(getItemId));
  }, [availableItems]);

  // Clear selection when navigating to a different folder or switching datasets
  useEffect(() => {
    clearSelectedItems();
    // clearSelectedItems is stable (useCallback with empty deps) and doesn't need to be in the dependency array
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [currentFolder, datasetId]);

  return {
    selectedItems,
    addSelectedItem,
    removeSelectedItem,
    clearSelectedItems,
    selectAllItems,
  };
}
