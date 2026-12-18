// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useRowLinks, useRowNavigation } from '@nemo/common/src/hooks/useRowNavigation';
import { renderHook } from '@testing-library/react';
import type React from 'react';

const navigate = vi.fn();

vi.mock('react-router', () => ({
  useNavigate: () => navigate,
}));

const mouseEvent = (init: Partial<React.MouseEvent> = {}) =>
  ({ metaKey: false, ctrlKey: false, button: 0, ...init }) as React.MouseEvent;

describe('useRowNavigation', () => {
  let openSpy: ReturnType<typeof vi.spyOn>;

  beforeEach(() => {
    navigate.mockClear();
    openSpy = vi.spyOn(window, 'open').mockImplementation(() => null);
  });

  afterEach(() => {
    openSpy.mockRestore();
  });

  it('should navigate in place on a plain click', () => {
    const { result } = renderHook(() => useRowNavigation());

    result.current(mouseEvent(), '/jobs/my-job');

    expect(navigate).toHaveBeenCalledWith('/jobs/my-job');
    expect(openSpy).not.toHaveBeenCalled();
  });

  it('should open a new tab on cmd+click', () => {
    const { result } = renderHook(() => useRowNavigation());

    result.current(mouseEvent({ metaKey: true }), '/jobs/my-job');

    expect(openSpy).toHaveBeenCalledWith('/jobs/my-job', '_blank', 'noopener,noreferrer');
    expect(navigate).not.toHaveBeenCalled();
  });

  it('should open a new tab on ctrl+click', () => {
    const { result } = renderHook(() => useRowNavigation());

    result.current(mouseEvent({ ctrlKey: true }), '/jobs/my-job');

    expect(openSpy).toHaveBeenCalledWith('/jobs/my-job', '_blank', 'noopener,noreferrer');
    expect(navigate).not.toHaveBeenCalled();
  });

  it('should navigate in place when there is no event', () => {
    const { result } = renderHook(() => useRowNavigation());

    result.current(undefined, '/jobs/my-job');

    expect(navigate).toHaveBeenCalledWith('/jobs/my-job');
    expect(openSpy).not.toHaveBeenCalled();
  });

  it('should open a new tab on middle click', () => {
    const { result } = renderHook(() => useRowNavigation());

    result.current(mouseEvent({ button: 1 }), '/jobs/my-job');

    expect(openSpy).toHaveBeenCalledWith('/jobs/my-job', '_blank', 'noopener,noreferrer');
    expect(navigate).not.toHaveBeenCalled();
  });
});

describe('useRowLinks', () => {
  const getHref = (row: { name?: string }) => (row.name ? `/jobs/${row.name}` : undefined);

  beforeEach(() => navigate.mockClear());

  it("opens the row's page on click and reports it as the row's href", () => {
    const { result } = renderHook(() => useRowLinks(getHref));

    result.current.onRowClick({ name: 'my-job' }, 0, mouseEvent());

    expect(navigate).toHaveBeenCalledWith('/jobs/my-job');
    expect(result.current.getRowHref({ name: 'my-job' })).toBe('/jobs/my-job');
  });

  it('keeps its handlers across renders while using the latest getter', () => {
    const { result, rerender } = renderHook(
      ({ prefix }) => useRowLinks((row: { name: string }) => `${prefix}/${row.name}`),
      { initialProps: { prefix: '/a' } }
    );
    const first = result.current;

    rerender({ prefix: '/b' });

    expect(result.current).toBe(first);
    expect(result.current.getRowHref({ name: 'x' })).toBe('/b/x');
  });

  it('opens nothing for a row without a page', () => {
    const { result } = renderHook(() => useRowLinks(getHref));

    result.current.onRowClick({}, 0, mouseEvent());

    expect(navigate).not.toHaveBeenCalled();
  });
});
