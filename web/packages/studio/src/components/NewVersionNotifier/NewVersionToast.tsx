// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { browserPage } from '@nemo/common/src/utils/browserPage';

export const NEW_VERSION_MESSAGE = 'A new version of Studio is available.';

/** Toast body offering to load the new Studio build. */
export function NewVersionToast() {
  return (
    <span>
      {NEW_VERSION_MESSAGE}{' '}
      <button type="button" className="text-primary underline" onClick={() => browserPage.reload()}>
        Reload
      </button>
    </span>
  );
}
