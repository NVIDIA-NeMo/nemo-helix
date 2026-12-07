// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  CreatableFilesetPicker,
  type CreatableFilesetPickerProps,
} from '@studio/components/CreatableFilesetPicker';
import type { FC } from 'react';

export type DatasetPickerProps = Omit<CreatableFilesetPickerProps, 'purpose'>;

export const DatasetPicker: FC<DatasetPickerProps> = (props) => (
  <CreatableFilesetPicker {...props} purpose="dataset" />
);
