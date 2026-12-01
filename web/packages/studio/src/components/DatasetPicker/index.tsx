// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { FilesetPicker, type FilesetPickerProps } from '@nemo/common/src/components/FilesetPicker';
import type { FilesetPickerNoun } from '@nemo/common/src/components/FilesetPicker/types';
import { getEntityReference } from '@nemo/common/src/namedEntity';
import { CreateDatasetPanel } from '@studio/components/CreateDatasetPanel';
import { type FC, useCallback, useState } from 'react';

const DATASET_NOUN: FilesetPickerNoun = { one: 'dataset', many: 'datasets' };

export type DatasetPickerProps = Omit<FilesetPickerProps, 'purpose' | 'noun' | 'onRequestNew'>;

export const DatasetPicker: FC<DatasetPickerProps> = ({ workspace, onChange, ...props }) => {
  const [panelOpen, setPanelOpen] = useState(false);
  const openPanel = useCallback(() => setPanelOpen(true), []);

  return (
    <>
      <FilesetPicker
        {...props}
        workspace={workspace}
        onChange={onChange}
        purpose="dataset"
        noun={DATASET_NOUN}
        onRequestNew={openPanel}
      />
      <CreateDatasetPanel
        open={panelOpen}
        workspace={workspace}
        onClose={() => setPanelOpen(false)}
        onCreated={(fileset) => onChange(getEntityReference(fileset), fileset)}
      />
    </>
  );
};
