// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

/** Tab ids for the model detail page, used as tab values and as the tab's URL path segment. */
export enum ModelDetailTab {
  Details = 'details',
  Adapters = 'adapters',
  Evaluations = 'evaluations',
  Files = 'files',
  Deployment = 'deployment',
  Training = 'training',
  Logs = 'logs',
}

export type ModelDetailParent = 'fine-tuning' | 'catalog';
