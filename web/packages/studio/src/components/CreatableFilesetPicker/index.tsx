// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { FilesetPicker, type FilesetPickerProps } from '@nemo/common/src/components/FilesetPicker';
import { getEntityReference } from '@nemo/common/src/namedEntity';
import { CreateFilesetPanel } from '@studio/components/CreateFilesetPanel';
import { PANEL_COPY, type PanelPurpose } from '@studio/components/CreateFilesetPanel/constants';
import { type FC, useCallback, useState } from 'react';

export interface CreatableFilesetPickerProps extends Omit<
  FilesetPickerProps,
  'purpose' | 'noun' | 'onRequestNew'
> {
  purpose: PanelPurpose;
}

/** A fileset picker whose New row opens the creation panel and selects the fileset it creates. */
export const CreatableFilesetPicker: FC<CreatableFilesetPickerProps> = ({
  workspace,
  onChange,
  purpose,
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
        purpose={purpose}
        noun={PANEL_COPY[purpose].pickerNoun}
        onRequestNew={openPanel}
      />
      <CreateFilesetPanel
        open={panelOpen}
        workspace={workspace}
        purpose={purpose}
        onClose={() => setPanelOpen(false)}
        onCreated={(fileset) => onChange(getEntityReference(fileset), fileset)}
      />
    </>
  );
};
