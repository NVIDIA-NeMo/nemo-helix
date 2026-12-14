# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Local filesystem storage backend."""

from __future__ import annotations

import logging
import os
import re
import shutil
import uuid
from contextlib import suppress
from dataclasses import dataclass, field
from stat import S_ISREG
from typing import (
    AsyncIterator,
)

import anyio
from anyio import open_file, to_thread
from nhx.common.files.storage_config import LocalStorageConfig as LocalStorageConfig
from nhx.core.files.app.backends.base import (
    ByteRange,
    FileInfo,
    StorageImpl,
)
from nhx.core.files.app.utils import warn_if_slow
from nhx.core.files.exceptions import InvalidPathError, NotFoundError

logger = logging.getLogger(__name__)
_os_open = os.open


def _revalidate_parent_dir(file_path: anyio.Path) -> None:
    """Open and close the parent directory so NFS refreshes its attributes.

    Best effort: if the parent cannot be opened, the retry that follows reports the miss.
    """
    with suppress(OSError):
        os.close(_os_open(os.fspath(file_path.parent), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)))


async def _open_revalidating_on_miss(file_path: anyio.Path) -> None:
    """Open and close a file, retrying once after revalidating its parent on a miss."""
    try:
        async with await open_file(file_path, mode="rb"):
            return
    except FileNotFoundError:
        await to_thread.run_sync(_revalidate_parent_dir, file_path)
    async with await open_file(file_path, mode="rb"):
        pass


@dataclass
class LocalStorageImpl(StorageImpl):
    config: LocalStorageConfig

    _path: anyio.Path = field(init=False)

    def __post_init__(self):
        self._path = anyio.Path(self.config.path)

    def _is_file(self, stat_info: os.stat_result) -> bool:
        """Simple helper that avoids another sys call if we already have stat info."""
        return S_ISREG(stat_info.st_mode)

    async def _validate_local_path(self, path: str) -> anyio.Path:
        # Resolve symlinks for consistent path comparison (e.g., /var -> /private/var on macOS)
        root = await self._path.resolve()
        resolved_path = await (root / path).resolve()

        if not resolved_path.is_relative_to(root):
            raise InvalidPathError(
                f"Path '{path}' resolves outside of the storage root. "
                "This may indicate a path traversal attack. "
                "Ensure that paths such as ../.. are not used in the path.",
            )

        return resolved_path

    async def _validate_file_exists(self, path: str, file_path: anyio.Path) -> None:
        """Validate that a file exists and is a regular file.

        Uses open() instead of stat() to avoid NFS negative dentry cache.
        NFS caches "file not found" responses, but open() triggers close-to-open
        consistency which forces revalidation with the server. A miss that persists
        is retried once after revalidating the parent directory.

        Args:
            path: The logical path (for error messages)
            file_path: The resolved filesystem path to check

        Raises:
            NotFoundError: If the file does not exist
            RuntimeError: If the path is a directory, not a file
        """
        try:
            await _open_revalidating_on_miss(file_path)
        except FileNotFoundError as exc:
            raise NotFoundError(f"File {path} does not exist in local storage at {file_path}") from exc
        except IsADirectoryError:
            raise RuntimeError(f"Path {path} is not a file in local storage")

    async def list_files(self, path: str | None = None) -> list[FileInfo]:
        return [file async for file in self._iter_file_info(path, strict=False)]

    async def iter_files(self, path: str | None = None) -> AsyncIterator[FileInfo]:
        async for file in self._iter_file_info(path, strict=True):
            yield file

    async def _iter_file_info(self, path: str | None, *, strict: bool) -> AsyncIterator[FileInfo]:
        # Resolve symlinks for consistent path comparison (e.g., /var -> /private/var on macOS)
        resolved_path = await self._path.resolve()
        full_path = resolved_path
        if path is not None:
            full_path = await self._validate_local_path(path)

        def handle_walk_error(error: OSError) -> None:
            # An absent path and a file path both have no directory contents.
            # Propagate other errors so an inventory cannot publish a partial result.
            if not isinstance(error, (FileNotFoundError, NotADirectoryError)):
                raise error

        async def _paths_to_traverse():
            yield full_path
            if not strict:
                # Keep the existing listing behavior when a directory cannot be scanned.
                async for path_object in full_path.rglob("*"):
                    yield path_object
                return
            directories = os.walk(str(full_path), onerror=handle_walk_error)
            while (directory := await to_thread.run_sync(next, directories, None)) is not None:
                root, _, files = directory
                for name in files:
                    yield anyio.Path(root, name)

        async for path_object in _paths_to_traverse():
            try:
                stat = await path_object.stat()
            except FileNotFoundError:
                continue
            if self._is_file(stat):
                relative_path = str(path_object.relative_to(resolved_path))
                yield FileInfo(path=relative_path, size=stat.st_size)

    async def get_file(self, path: str) -> FileInfo:
        """Return info for one file; a directory path falls back to the first file listed under it.

        Opens the file rather than stat()-ing it, for the NFS reason in
        ``_validate_file_exists``: a file just written by another replica can
        otherwise read as missing. On a miss, the parent directory is revalidated
        and the open is retried once, because NFS can keep a cached miss for a
        while after the file appears. Opens nonblocking so a FIFO with no writer
        does not hang before ``fstat`` sees it is not a regular file. A file that is
        stat-able but not readable by this process falls back to the metadata-only
        listing, so an unreadable local cache entry cannot hide its size.
        """
        file_path = await self._validate_local_path(path)

        def _open_and_fstat() -> os.stat_result | None:
            flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
            try:
                try:
                    fd = _os_open(file_path, flags)
                except FileNotFoundError:
                    _revalidate_parent_dir(file_path)
                    fd = _os_open(file_path, flags)
            except PermissionError:
                return None
            try:
                return os.fstat(fd)
            finally:
                os.close(fd)

        try:
            stat = await to_thread.run_sync(_open_and_fstat)
        except (FileNotFoundError, NotADirectoryError) as exc:
            raise NotFoundError(f"File not found for path: {path}") from exc
        except IsADirectoryError:
            return await super().get_file(path)
        if stat is None or not self._is_file(stat):
            return await super().get_file(path)
        root = await self._path.resolve()
        return FileInfo(path=str(file_path.relative_to(root)), size=stat.st_size)

    async def download(self, path: str, byte_range: ByteRange | None) -> AsyncIterator[bytes]:
        file_path = await self._validate_local_path(path)
        await self._validate_file_exists(path, file_path)

        async def _gen() -> AsyncIterator[bytes]:
            try:
                async with await open_file(file_path, mode="rb") as file:
                    if byte_range is not None:
                        start = byte_range.start
                        await file.seek(start)
                        while start <= byte_range.end:
                            chunk = await file.read(min(self.config.read_chunk_size, byte_range.end - start + 1))
                            if not chunk:
                                break
                            start += len(chunk)
                            yield chunk
                    else:
                        while chunk := await file.read(self.config.read_chunk_size):
                            yield chunk
            except FileNotFoundError as exc:
                # Eviction between validation and opening is a cache miss, not
                # a broken stream. An already-open POSIX reader survives unlink.
                raise NotFoundError(f"File {path} no longer exists in local storage") from exc

        return _gen()

    async def prune_cache_versions(self, current_path: str, max_versions: int) -> None:
        """Retain the current S3 cache entry and the newest completed siblings.

        The caller holds the object-wide writer lock. Only hash-named completed
        entries are candidates; uploads' temporary files are never removed.
        POSIX unlink leaves already-open readers' file descriptors intact.
        """
        current = await self._validate_local_path(current_path)
        siblings: list[tuple[int, str, anyio.Path]] = []
        async for candidate in current.parent.iterdir():
            if candidate == current or re.fullmatch(r"[0-9a-f]{64}", candidate.name) is None:
                continue
            try:
                stat = await candidate.stat()
            except FileNotFoundError:
                continue
            if self._is_file(stat):
                siblings.append((stat.st_mtime_ns, candidate.name, candidate))
        siblings.sort(reverse=True)
        for _, _, candidate in siblings[max_versions - 1 :]:
            try:
                await candidate.unlink()
            except FileNotFoundError:
                pass

    async def upload(
        self,
        path: str,
        fstream: AsyncIterator[bytes],
        content_length: int | None = None,
    ) -> FileInfo:
        """Upload file to local storage path.

        Writes to a temporary file first, then atomically moves to final destination.
        This prevents partial/corrupt files if process crashes during write.

        Args:
            path: Path within storage to write file
            fstream: Async iterator of bytes to write
        """
        file_path = await self._validate_local_path(path)

        # Create parent directories if they don't exist
        await file_path.parent.mkdir(parents=True, exist_ok=True)

        # Use temp file in same directory to ensure atomic rename on same filesystem
        # UUID prevents collisions from concurrent writes
        temp_suffix = f".tmp.{uuid.uuid4().hex[:8]}"
        temp_path = file_path.with_suffix(file_path.suffix + temp_suffix)

        success = False
        try:
            # Pre-allocate buffer to avoid repeated reallocations during extend().
            # We use slice assignment to copy chunks in, which is O(chunk_size)
            # rather than O(buffer_size) like extend() can be when reallocating.
            buffer_size = self.config.write_buffer_size
            write_buffer = bytearray(buffer_size)
            buffer_pos = 0
            total_bytes = 0

            async with await open_file(temp_path, "wb") as dest_file:
                async for chunk in fstream:
                    chunk_len = len(chunk)
                    total_bytes += chunk_len

                    # If chunk would overflow buffer, flush first
                    if buffer_pos + chunk_len > buffer_size:
                        if buffer_pos > 0:
                            async with warn_if_slow("write", path=path, bytes=buffer_pos):
                                await dest_file.write(memoryview(write_buffer)[:buffer_pos])
                            buffer_pos = 0

                        # If chunk is larger than buffer, write it directly
                        if chunk_len > buffer_size:
                            async with warn_if_slow("write", path=path, bytes=chunk_len):
                                await dest_file.write(chunk)
                            continue

                    # Copy chunk into buffer using slice assignment (no reallocation)
                    write_buffer[buffer_pos : buffer_pos + chunk_len] = chunk
                    buffer_pos += chunk_len

                # Write any remaining buffered data
                if buffer_pos > 0:
                    async with warn_if_slow("write", path=path, bytes=buffer_pos):
                        await dest_file.write(memoryview(write_buffer)[:buffer_pos])

                # Flush and fsync to ensure data is on the NFS server before rename.
                # This helps with NFS consistency - other clients are more likely to
                # see the file after rename if the data has been flushed to server.
                await dest_file.flush()
                await to_thread.run_sync(os.fsync, dest_file.wrapped.fileno())

            # Atomic rename to final destination
            # This works on POSIX systems including NFS (rename is atomic)
            await temp_path.rename(file_path)

            # Fsync the parent directory to ensure the rename is durable and visible.
            # This is especially important for NFS where directory entries may be cached.
            def _fsync_dir() -> None:
                dir_fd = os.open(str(file_path.parent), os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)

            await to_thread.run_sync(_fsync_dir)

            success = True
            return FileInfo(path=path, size=total_bytes)
        except Exception:
            logger.exception(f"Failed to upload file {path} to local storage")
            raise
        finally:
            # If we didn't use this separate CancelScope, the `await` calls
            # within the cleanup would immediately fail due to anyio's level-cancellation.
            with anyio.CancelScope(shield=True):
                try:
                    # Clean up temp file if it still exists (upload failed before rename)
                    if not success and await temp_path.exists():
                        await temp_path.unlink()
                        logger.warning(f"Cleaned up temporary file for {path}")
                except Exception:
                    logger.exception(f"Failed to clean up temporary file for {path}")

    async def validate_storage(self):
        """Validate that the local storage path exists and is accessible. Creates the directory if it doesn't exist."""
        storage_path = anyio.Path(self.config.path)

        if not await storage_path.exists():
            logger.info(f"Local storage path {storage_path} does not exist. Creating directory.")
            await storage_path.mkdir(parents=True, exist_ok=True)

        if not await storage_path.is_dir():
            raise RuntimeError(f"Local storage path {storage_path} is not a directory.")

        # For write access check, we still need to use os.access since anyio.Path doesn't have this
        # But we can convert to str for the check
        if not os.access(str(storage_path), os.W_OK):
            raise RuntimeError(f"Local storage path {storage_path} is not writable.")

    async def create_storage(self, exist_ok: bool = False):
        await self._path.mkdir(parents=True, exist_ok=exist_ok)

    async def delete(self, path: str) -> FileInfo:
        """Delete a file from local storage."""
        file_path = await self._validate_local_path(path)
        await self._validate_file_exists(path, file_path)

        stat = await file_path.stat()

        # Capture file info before deletion
        file_info = FileInfo(path=path, size=stat.st_size)

        await file_path.unlink()
        logger.info(f"Deleted file {path} from local storage")

        return file_info

    async def delete_all(self) -> None:
        """Delete the entire storage directory and all its contents."""

        if await self._path.exists():
            await to_thread.run_sync(shutil.rmtree, str(self._path))
            logger.info(f"Deleted storage directory {self._path}")

    def get_duckdb_path(self, path: str) -> str:
        """Return filesystem path for DuckDB access."""
        return str(self._path / path)
