# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
from pathlib import Path

import pytest
from nhx.rl.tasks.training.datasets.preparation import prepare_dataset, select_dataset_files


@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        (["train.jsonl", "validation.jsonl"], (["train.jsonl"], ["validation.jsonl"])),
        (["training.jsonl", "val.jsonl", "eval.jsonl"], (["training.jsonl"], ["val.jsonl"])),
        (["train_part-0.jsonl", "dev.jsonl"], (["train_part-0.jsonl"], ["dev.jsonl"])),
        (["data.jsonl"], (["data.jsonl"], [])),
        (["train.json", "validation.jsonl"], (["train.json"], ["validation.jsonl"])),
    ],
)
def test_select_dataset_files_reads_the_train_and_val_patterns(
    paths: list[str], expected: tuple[list[str], list[str]]
) -> None:
    assert select_dataset_files(paths) == expected


def test_prepare_dataset_reads_json_arrays(tmp_path: Path) -> None:
    rows = [{"prompt": f"p{i}", "completion": "a"} for i in range(4)]
    (tmp_path / "train.json").write_text(json.dumps(rows[:2], indent=2), encoding="utf-8")
    (tmp_path / "train_more.jsonl").write_text(json.dumps(rows[2]) + "\n", encoding="utf-8")
    (tmp_path / "validation.json").write_text(json.dumps(rows[3]) + "\n", encoding="utf-8")  # JSON Lines

    prepared = prepare_dataset(tmp_path, output_dir=tmp_path / "merged")

    assert (prepared.train_samples, prepared.validation_samples) == (3, 1)
    assert [json.loads(line) for line in prepared.train_file.read_text().splitlines()] == rows[:3]

    (tmp_path / "train.json").write_text(json.dumps([1]), encoding="utf-8")
    with pytest.raises(ValueError, match="must be a JSON array of objects"):
        prepare_dataset(tmp_path, output_dir=tmp_path / "merged")
