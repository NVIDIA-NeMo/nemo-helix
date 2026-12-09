// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useLocalStorage } from '@studio/util/hooks/useLocalStorage';
import { renderHook, act } from '@testing-library/react';

describe('useLocalStorage', () => {
  beforeEach(() => {
    localStorage.clear();
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('returns default value when no stored value exists', () => {
    const { result } = renderHook(() => useLocalStorage('test-key', 'default'));
    expect(result.current[0]).toBe('default');
  });

  it('returns undefined when no default and no stored value', () => {
    const { result } = renderHook(() => useLocalStorage('test-key'));
    expect(result.current[0]).toBeUndefined();
  });

  it('reads existing value from localStorage', () => {
    localStorage.setItem('test-key', JSON.stringify('stored-value'));
    const { result } = renderHook(() => useLocalStorage('test-key', 'default'));
    expect(result.current[0]).toBe('stored-value');
  });

  it('setValue updates state and localStorage', () => {
    const { result } = renderHook(() => useLocalStorage<string>('test-key', 'initial'));

    act(() => {
      result.current[1]('updated');
    });

    expect(result.current[0]).toBe('updated');
    expect(localStorage.getItem('test-key')).toBe(JSON.stringify('updated'));
  });

  it('deleteValue removes from state and localStorage', () => {
    localStorage.setItem('test-key', JSON.stringify('to-delete'));
    const { result } = renderHook(() => useLocalStorage<string>('test-key', 'default'));

    expect(result.current[0]).toBe('to-delete');

    act(() => {
      result.current[2]();
    });

    // With no stored value, the snapshot falls back to the default.
    expect(result.current[0]).toBe('default');
    expect(localStorage.getItem('test-key')).toBeNull();
  });

  it('handles objects as values', () => {
    const obj = { name: 'test', count: 42 };
    const { result } = renderHook(() => useLocalStorage<typeof obj>('obj-key'));

    act(() => {
      result.current[1](obj);
    });

    expect(result.current[0]).toEqual(obj);
    expect(JSON.parse(localStorage.getItem('obj-key')!)).toEqual(obj);
  });

  it('falls back to default when localStorage has invalid JSON', () => {
    localStorage.setItem('bad-key', 'not-json{');

    // SyntaxError from JSON.parse is caught → returns defaultValue
    const { result } = renderHook(() => useLocalStorage('bad-key', 'fallback'));

    expect(result.current[0]).toBe('fallback');
  });

  it('reacts to storage events from other tabs', () => {
    const { result } = renderHook(() => useLocalStorage<string>('test-key', 'default'));
    expect(result.current[0]).toBe('default');

    act(() => {
      // Simulate another tab writing the key. `storage` events don't touch this tab's
      // localStorage automatically, so set the value first.
      localStorage.setItem('test-key', JSON.stringify('from-other-tab'));
      window.dispatchEvent(new StorageEvent('storage', { key: 'test-key' }));
    });

    expect(result.current[0]).toBe('from-other-tab');
  });

  it('keeps two hooks on the same key in sync within a tab', () => {
    const { result: a } = renderHook(() => useLocalStorage<string>('shared', 'default'));
    const { result: b } = renderHook(() => useLocalStorage<string>('shared', 'default'));

    act(() => {
      a.current[1]('written-by-a');
    });

    expect(a.current[0]).toBe('written-by-a');
    expect(b.current[0]).toBe('written-by-a');
  });

  it('returns a stable reference across re-renders when the value is unchanged', () => {
    localStorage.setItem('obj-key', JSON.stringify({ a: 1 }));
    const { result, rerender } = renderHook(() => useLocalStorage<{ a: number }>('obj-key'));

    const first = result.current[0];
    rerender();
    expect(result.current[0]).toBe(first);
  });

  it('does not loop when the default value is a fresh reference each render', () => {
    // A callsite passing an inline `[]` produces a new default reference every render.
    // The snapshot must stay stable to avoid the "getSnapshot should be cached" loop.
    const { result, rerender } = renderHook(() => useLocalStorage<string[]>('missing-key', []));

    const first = result.current[0];
    rerender();
    expect(result.current[0]).toBe(first);
    expect(result.current[0]).toEqual([]);
  });

  describe('when localStorage is unavailable', () => {
    // The fallback map is module state, so each test uses its own key instead of resetting it.
    const blocked = () => {
      throw new DOMException('Blocked', 'SecurityError');
    };
    const blockWrites = () => {
      vi.spyOn(window.localStorage, 'setItem').mockImplementation(blocked);
    };

    it('returns a failed write on the next read in the same instance', () => {
      blockWrites();
      const { result } = renderHook(() => useLocalStorage<string>('fb-same', 'default'));

      act(() => {
        result.current[1]('in-memory');
      });

      expect(result.current[0]).toBe('in-memory');
    });

    it('shares a failed write with a second instance on the same key', () => {
      blockWrites();
      const { result: a } = renderHook(() => useLocalStorage<string>('fb-shared', 'default'));
      const { result: b } = renderHook(() => useLocalStorage<string>('fb-shared', 'default'));

      act(() => {
        a.current[1]('in-memory');
      });

      expect(b.current[0]).toBe('in-memory');
    });

    it('keeps the in-memory value for an instance mounted after the write', () => {
      blockWrites();
      const { result: a } = renderHook(() => useLocalStorage<string>('fb-remount', 'default'));
      act(() => {
        a.current[1]('in-memory');
      });

      const { result: b } = renderHook(() => useLocalStorage<string>('fb-remount', 'default'));

      expect(b.current[0]).toBe('in-memory');
    });

    it('clears the fallback on a later successful write', () => {
      const setItem = vi.spyOn(window.localStorage, 'setItem').mockImplementation(blocked);
      const { result } = renderHook(() => useLocalStorage<string>('fb-recover', 'default'));
      act(() => {
        result.current[1]('in-memory');
      });
      expect(result.current[0]).toBe('in-memory');

      setItem.mockRestore();
      act(() => {
        result.current[1]('persisted');
      });
      expect(result.current[0]).toBe('persisted');
      expect(localStorage.getItem('fb-recover')).toBe(JSON.stringify('persisted'));

      act(() => {
        localStorage.setItem('fb-recover', JSON.stringify('from-other-tab'));
        window.dispatchEvent(new StorageEvent('storage', { key: 'fb-recover' }));
      });
      expect(result.current[0]).toBe('from-other-tab');
    });

    it('drops the fallback when another tab writes or removes the key', () => {
      const setItem = vi.spyOn(window.localStorage, 'setItem').mockImplementation(blocked);
      const { result } = renderHook(() => useLocalStorage<string>('fb-external', 'default'));
      act(() => {
        result.current[1]('in-memory');
      });
      setItem.mockRestore();

      act(() => {
        window.dispatchEvent(new StorageEvent('storage', { key: 'other-key' }));
      });
      expect(result.current[0]).toBe('in-memory');

      act(() => {
        localStorage.setItem('fb-external', JSON.stringify('from-other-tab'));
        window.dispatchEvent(new StorageEvent('storage', { key: 'fb-external' }));
      });
      expect(result.current[0]).toBe('from-other-tab');

      act(() => {
        localStorage.removeItem('fb-external');
        window.dispatchEvent(new StorageEvent('storage', { key: 'fb-external' }));
      });
      expect(result.current[0]).toBe('default');
    });

    it('drops the fallback on an external change even when no hook is mounted', () => {
      const setItem = vi.spyOn(window.localStorage, 'setItem').mockImplementation(blocked);
      const { result, unmount } = renderHook(() =>
        useLocalStorage<string>('fb-unmounted', 'default')
      );
      act(() => {
        result.current[1]('in-memory');
      });
      setItem.mockRestore();
      unmount();

      localStorage.setItem('fb-unmounted', JSON.stringify('from-other-tab'));
      window.dispatchEvent(new StorageEvent('storage', { key: 'fb-unmounted' }));

      const { result: remounted } = renderHook(() =>
        useLocalStorage<string>('fb-unmounted', 'default')
      );
      expect(remounted.current[0]).toBe('from-other-tab');
    });

    it('drops the fallback on an external removal or clear when no hook is mounted', () => {
      const setItem = vi.spyOn(window.localStorage, 'setItem').mockImplementation(blocked);
      const { result: a, unmount: unmountA } = renderHook(() =>
        useLocalStorage<string>('fb-unmounted-rm', 'default')
      );
      const { result: b, unmount: unmountB } = renderHook(() =>
        useLocalStorage<string>('fb-unmounted-clear', 'default')
      );
      act(() => {
        a.current[1]('in-memory');
        b.current[1]('in-memory');
      });
      setItem.mockRestore();
      unmountA();
      unmountB();

      window.dispatchEvent(new StorageEvent('storage', { key: 'fb-unmounted-rm' }));
      const { result: remountedA } = renderHook(() =>
        useLocalStorage<string>('fb-unmounted-rm', 'default')
      );
      expect(remountedA.current[0]).toBe('default');

      window.dispatchEvent(new StorageEvent('storage', { key: null }));
      const { result: remountedB } = renderHook(() =>
        useLocalStorage<string>('fb-unmounted-clear', 'default')
      );
      expect(remountedB.current[0]).toBe('default');
    });

    it('keeps the fallback when another key changes with no hook mounted', () => {
      const setItem = vi.spyOn(window.localStorage, 'setItem').mockImplementation(blocked);
      const { result, unmount } = renderHook(() => useLocalStorage<string>('fb-keep', 'default'));
      act(() => {
        result.current[1]('in-memory');
      });
      setItem.mockRestore();
      unmount();

      window.dispatchEvent(new StorageEvent('storage', { key: 'unrelated' }));

      const { result: remounted } = renderHook(() => useLocalStorage<string>('fb-keep', 'default'));
      expect(remounted.current[0]).toBe('in-memory');
    });

    it('drops the fallback when another tab clears storage', () => {
      const setItem = vi.spyOn(window.localStorage, 'setItem').mockImplementation(blocked);
      const { result } = renderHook(() => useLocalStorage<string>('fb-clear', 'default'));
      act(() => {
        result.current[1]('in-memory');
      });
      setItem.mockRestore();

      act(() => {
        window.dispatchEvent(new StorageEvent('storage', { key: null }));
      });

      expect(result.current[0]).toBe('default');
    });

    it('returns the in-memory value when reads throw, and the default otherwise', () => {
      vi.spyOn(window.localStorage, 'getItem').mockImplementation(blocked);
      blockWrites();
      const { result: withValue } = renderHook(() => useLocalStorage<string>('fb-read', 'default'));
      const { result: withoutValue } = renderHook(() =>
        useLocalStorage<string>('fb-read-none', 'default')
      );

      expect(withValue.current[0]).toBe('default');
      act(() => {
        withValue.current[1]('in-memory');
      });

      expect(withValue.current[0]).toBe('in-memory');
      expect(withoutValue.current[0]).toBe('default');
    });

    it('deleteValue clears the in-memory value', () => {
      vi.spyOn(window.localStorage, 'removeItem').mockImplementation(blocked);
      blockWrites();
      const { result } = renderHook(() => useLocalStorage<string>('fb-delete', 'default'));
      act(() => {
        result.current[1]('in-memory');
      });
      expect(result.current[0]).toBe('in-memory');

      act(() => {
        result.current[2]();
      });

      expect(result.current[0]).toBe('default');
    });
  });
});
