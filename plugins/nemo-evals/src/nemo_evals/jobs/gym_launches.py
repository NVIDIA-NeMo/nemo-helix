# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Observe logical DeepSWE launches at the worker's broker, without recording command lines."""

from threading import Lock
from typing import Literal

Role = Literal["agent", "verifier"]


def _launch(command: str) -> Role | None:
    if "bash /tests/test.sh" in command:
        return "verifier"
    if "/process_supervisor.sh" in command and "/harness_runner.sh" in command and "/params.sh" in command:
        return "agent"
    return None


class Launches:
    """The broker and collection run on different threads.

    The approved DeepSWE dataset has one distinct image per task. Ignore phase
    labels from the host and assign the permitted roles in lifecycle order.
    """

    def __init__(self, tasks, *, live: bool):
        self._duplicate = False
        self.live = live
        images = [task.metadata["gym_row_extras"]["image"] for task in tasks]
        self.by_image = {image: i for i, image in enumerate(images)}
        if not images or not all(images) or len(images) != len(self.by_image):
            raise ValueError("Expected one distinct image per approved task")
        self._lock = Lock()
        self._ids: dict[tuple[int, Role], str] = {}
        self._episodes: dict[str, tuple[int, Role]] = {}
        self._seen: set[tuple[int, Role]] = set()
        self._launches: dict[tuple[int, Role], str] = {}

    async def reserve(self, episode_id: str, image: str) -> Role:
        index = self.by_image[image]
        with self._lock:
            role: Role = "agent" if self.live and (index, "agent") not in self._seen else "verifier"
            key = (index, role)
            if (
                key not in self._seen
                and episode_id not in self._episodes
                and all(i != index for i, _ in self._episodes.values())
            ):
                self._episodes[episode_id] = key
                self._seen.add(key)
                self._ids[key] = episode_id
                return role
            self._duplicate = True
        raise ValueError("duplicate episode")

    async def exec_started(self, episode_id: str, command: str) -> None:
        role = _launch(command)
        if role is None:
            return
        with self._lock:
            key = self._episodes[episode_id]
            if key[1] == role and key not in self._launches:
                self._launches[key] = "unknown"
                return
            self._duplicate = True
        raise ValueError("duplicate launch")

    def exec_returned(self, episode_id: str, command: str) -> None:
        if _launch(command):
            with self._lock:
                self._launches[self._episodes[episode_id]] = "confirmed"

    def closed(self, episode_id: str) -> None:
        with self._lock:
            self._episodes.pop(episode_id, None)

    def snapshot(self, index):
        with self._lock:
            return {role: state for (i, role), state in self._launches.items() if i == index}

    def counts(self):
        with self._lock:
            return {role: sum(r == role for _, r in self._seen) for role in ("agent", "verifier")}

    def all_closed(self) -> bool:
        with self._lock:
            return not self._episodes

    def attach(self, rows):
        """Use the final broker state, including violations observed after an HTTP reply."""
        with self._lock:
            if self._duplicate:
                raise ValueError("duplicate launch")
            for row in rows:
                index = row["_ng_task_index"]
                row["_nhx_launches"] = {role: state for (i, role), state in self._launches.items() if i == index}
                row["_nhx_episode_ids"] = {role: ep for (i, role), ep in self._ids.items() if i == index}
