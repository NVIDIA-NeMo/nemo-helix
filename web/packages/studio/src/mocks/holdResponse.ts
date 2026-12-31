// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

// Studio's ES2023 lib does not include Promise.withResolvers.
export function holdResponse<T = void>() {
  let release!: (value: T) => void;
  const gate = new Promise<T>((resolve) => {
    release = resolve;
  });
  return { gate, release, started: vi.fn() };
}
