// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { isModelPanelTab } from '@studio/components/sidePanels/ModelPanels/ModelPanel/constants';
import { ModelDetailTab } from '@studio/routes/ModelDetailRoute/constants';

describe('isModelPanelTab', () => {
  it.each([ModelDetailTab.Details, ModelDetailTab.Chat])('accepts %s', (value) => {
    expect(isModelPanelTab(value)).toBe(true);
  });

  it.each([undefined, '', 'unknown', ModelDetailTab.Evaluations, ModelDetailTab.Files])(
    'rejects %s',
    (value) => {
      expect(isModelPanelTab(value)).toBe(false);
    }
  );
});
