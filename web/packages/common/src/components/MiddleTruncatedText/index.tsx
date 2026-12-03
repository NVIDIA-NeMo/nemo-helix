// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { type FC, useLayoutEffect, useRef, useState } from 'react';

let measureCanvasContext: CanvasRenderingContext2D | null = null;

function measureTextWidth(text: string, font: string): number {
  measureCanvasContext ??= document.createElement('canvas').getContext('2d');
  if (!measureCanvasContext) {
    return text.length * 8;
  }
  measureCanvasContext.font = font;
  return measureCanvasContext.measureText(text).width;
}

/** Shrinks from whichever side is longer so the trailing, most-distinguishing part of similar values survives. */
export function truncateMiddleToWidth(text: string, font: string, maxWidth: number): string {
  if (measureTextWidth(text, font) <= maxWidth) {
    return text;
  }
  const ellipsis = '\u2026';
  let head = Math.ceil(text.length / 2);
  let tail = text.length - head;
  while (head + tail > 0) {
    const candidate = `${text.slice(0, head)}${ellipsis}${text.slice(text.length - tail)}`;
    if (measureTextWidth(candidate, font) <= maxWidth) {
      return candidate;
    }
    if (head > tail) {
      head -= 1;
    } else {
      tail -= 1;
    }
  }
  return ellipsis;
}

/**
 * Renders `text`, ellipsizing from the middle to fit its own allocated width instead of the end --
 * so values sharing a long common prefix (e.g. `nvidia-nemotron-3-super-120b-a12b` vs.
 * `...-ultra-550b-a55b`) stay distinguishable once selected. `w-full` makes its layout box track
 * the trigger's own already-constrained width rather than shrink-wrapping to the text content.
 *
 * `useLayoutEffect`, not `useEffect`: the truncated width depends on layout that isn't known until
 * after mount, but computing it in a post-paint effect would flash the untruncated (CSS
 * end-ellipsized) text for one frame on every mount with a pre-selected long value.
 */
export interface MiddleTruncatedTextProps {
  text: string;
}

export const MiddleTruncatedText: FC<MiddleTruncatedTextProps> = ({ text }) => {
  const ref = useRef<HTMLSpanElement | null>(null);
  const [display, setDisplay] = useState(text);

  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) {
      return;
    }
    const recompute = () => {
      const width = el.getBoundingClientRect().width;
      if (width === 0) {
        return;
      }
      setDisplay(truncateMiddleToWidth(text, getComputedStyle(el).font, width));
    };
    recompute();
    const observer = new ResizeObserver(recompute);
    observer.observe(el);
    return () => observer.disconnect();
  }, [text]);

  return (
    <span ref={ref} className="block w-full text-left">
      {display}
    </span>
  );
};
