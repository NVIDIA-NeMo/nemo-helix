// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { FilesetPicker, type FilesetPickerProps } from '@nemo/common/src/components/FilesetPicker';
import type { FilesetPickerNoun } from '@nemo/common/src/components/FilesetPicker/types';
import { getEntityReference } from '@nemo/common/src/namedEntity';
import { FilesetPurpose } from '@nemo/sdk/generated/platform/schema/FilesetPurpose';
import { CreateDatasetPanel } from '@studio/components/CreateDatasetPanel';
import { type FC, useCallback, useState } from 'react';

const MODEL_FILESET_NOUN: FilesetPickerNoun = { one: 'model fileset', many: 'model filesets' };

export type ModelFilesetPickerProps = Omit<FilesetPickerProps, 'purpose' | 'noun' | 'onRequestNew'>;

export const ModelFilesetPicker: FC<ModelFilesetPickerProps> = ({
  workspace,
  onChange,
  ...props
}) => {
  const [panelOpen, setPanelOpen] = useState(false);
  const openPanel = useCallback(() => setPanelOpen(true), []);

  return (
    <>
      <FilesetPicker
        {...props}
        workspace={workspace}
        onChange={onChange}
        purpose={FilesetPurpose.model}
        noun={MODEL_FILESET_NOUN}
        onRequestNew={openPanel}
      />
      <CreateDatasetPanel
        open={panelOpen}
        workspace={workspace}
        purpose={FilesetPurpose.model}
        onClose={() => setPanelOpen(false)}
        onCreated={(fileset) => onChange(getEntityReference(fileset), fileset)}
      />
    </>
  );
};
