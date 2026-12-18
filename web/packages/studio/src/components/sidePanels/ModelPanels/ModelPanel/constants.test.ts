// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { isModelPanelTab, ModelPanelTab } from '@studio/components/sidePanels/ModelPanels/ModelPanel/constants';

describe('isModelPanelTab', () => {
  it.each([ModelPanelTab.Details, ModelPanelTab.Chat])('accepts %s', (value) => {
    expect(isModelPanelTab(value)).toBe(true);
  });

  it.each([undefined, '', 'unknown', 'evaluations', 'files'])(
    'rejects %s',
    (value) => {
      expect(isModelPanelTab(value)).toBe(false);
    }
  );
});
