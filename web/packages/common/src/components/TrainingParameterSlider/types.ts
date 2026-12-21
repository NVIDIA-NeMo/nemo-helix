// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { Slider } from '@nvidia/foundations-react-core';
import type { ComponentProps } from 'react';

type SliderProps = ComponentProps<typeof Slider>;

export type HyperparameterFieldMetadata<T> = {
  readonly [K in keyof Required<T>]: {
    readonly name: string;
    readonly min: number;
    readonly max: number;
    readonly description?: string;
    readonly default: number;
    readonly step?: SliderProps['step'];
    readonly values?: readonly number[];
    readonly customSteps?: SliderProps['customSteps'];
  };
};
