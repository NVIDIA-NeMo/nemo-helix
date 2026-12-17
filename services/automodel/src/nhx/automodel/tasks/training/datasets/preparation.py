# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# NVIDIA CORPORATION, its affiliates and licensors retain all intellectual
# property and proprietary rights in and to this material, related
# documentation and any modifications thereto. Any use, reproduction,
# disclosure or distribution of this material and related documentation
# without an express license agreement from NVIDIA CORPORATION or
# its affiliates is strictly prohibited.

"""Dataset discovery, merge/split, and schedule helpers for Automodel training."""

import json
import logging
import random
import re
import shutil
import subprocess
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Optional, Union

from nhx.automodel.app.constants import DEFAULT_SEED
from nhx.customization_common import dataset_files

logger = logging.getLogger(__name__)

# Dataset directory constants for merged files (we control this structure)
MERGED_DIR = "merged"
TRAIN_FILE = "train.jsonl"
VAL_FILE = "validation.jsonl"


class DatasetSchema(str, Enum):
    """Detected dataset schema type."""

    CHAT = "chat"  # OpenAI messages format: {"messages": [...]}
    SFT = "sft"  # Prompt/completion: {"prompt": ..., "completion": ...}
    CUSTOM = "custom"  # Custom columns via prompt_template
    EMBEDDING = "embedding"  # Retrieval format: {"query": ..., "pos_doc": ..., "neg_doc": [...]}


class DatasetFormatError(Exception):
    """Raised when dataset format is invalid or unsupported."""

    pass


def detect_dataset_schema(
    file_path: Path,
    prompt_template: str | None = None,
) -> tuple[DatasetSchema, tuple[str, ...] | None]:
    """
    Detect dataset schema by sampling the first line.

    Supports four formats:
    1. Chat format: {"messages": [{"role": "user", ...}, {"role": "assistant", ...}]}
    2. Embedding format: {"query": "...", "pos_doc": "...", "neg_doc": ["...", "..."]}
    3. SFT format: {"prompt": "...", "completion": "..."}
    4. Custom format: Any two-column format specified via prompt_template like "{input} {output}"

    Args:
        file_path: Path to the JSONL dataset file.
        prompt_template: Optional template string with two placeholders like "{input} {output}".

    Returns:
        Tuple of (schema_type, column_keys) where:
        - CHAT: column_keys is None
        - EMBEDDING: column_keys is ("query", "pos_doc", "neg_doc")
        - SFT/CUSTOM: column_keys is (question_col, answer_col)

    Raises:
        DatasetFormatError: If the dataset format cannot be detected or is invalid.
    """
    with open(file_path, "r", encoding="utf-8") as f:
        line = f.readline()

    try:
        obj: dict[str, Any] = json.loads(line)
    except json.JSONDecodeError as e:
        raise DatasetFormatError(f"Invalid JSON in {file_path}: {e}")

    # Check for chat format (OpenAI messages)
    if "messages" in obj and isinstance(obj["messages"], list):
        if len(obj["messages"]) > 0 and isinstance(obj["messages"][0], dict):
            if "role" in obj["messages"][0]:
                logger.info(f"Detected chat dataset format in {file_path}")
                return DatasetSchema.CHAT, None

    # Check for embedding/retrieval format
    # Format: {"query": "...", "pos_doc": "...", "neg_doc": ["...", "..."]}
    if "query" in obj and "pos_doc" in obj and "neg_doc" in obj:
        if isinstance(obj["query"], str) and isinstance(obj["pos_doc"], str) and isinstance(obj["neg_doc"], list):
            logger.info(f"Detected embedding/retrieval dataset format in {file_path}")
            return DatasetSchema.EMBEDDING, ("query", "pos_doc", "neg_doc")

    # Check for custom prompt_template format
    if prompt_template:
        keys = re.findall(r"\{(.*?)\}", prompt_template)
        if len(keys) == 2:
            # Validate keys exist in data
            if all(k in obj for k in keys):
                logger.info(f"Detected custom template format with keys {keys}")
                return DatasetSchema.CUSTOM, (keys[0], keys[1])
            else:
                raise DatasetFormatError(
                    f"prompt_template keys {keys} not found in dataset. Available keys: {list(obj.keys())}"
                )
        else:
            raise DatasetFormatError(f"prompt_template must have exactly 2 placeholders, got: {prompt_template}")

    # Check for standard SFT format (prompt/completion)
    if "prompt" in obj and "completion" in obj:
        logger.info(f"Detected SFT (prompt/completion) format in {file_path}")
        return DatasetSchema.SFT, ("prompt", "completion")

    # Fallback - try to find any two string columns
    string_cols = [k for k, v in obj.items() if isinstance(v, str)]
    if len(string_cols) >= 2:
        logger.warning(f"Could not detect standard format, using first two string columns: {string_cols[:2]}")
        return DatasetSchema.SFT, (string_cols[0], string_cols[1])

    raise DatasetFormatError(
        f"Could not detect dataset format. Expected 'messages' (chat) or "
        f"'prompt'/'completion' (SFT) columns. Found: {list(obj.keys())}"
    )


def _count_jsonl_samples_python(file_path: Path) -> int:
    """Pure Python implementation of line counting (fallback)."""
    count = 0
    with open(file_path, "r", encoding="utf-8") as f:
        for line in f:
            if line.strip():  # Non-empty line
                count += 1
    return count


def count_jsonl_samples(file_path: Path) -> int:
    """
    Count the number of non-empty lines in a JSONL file.

    Uses grep for efficiency with large files when available,
    falls back to pure Python implementation otherwise.

    Args:
        file_path: Path to the JSONL file.

    Returns:
        Number of non-empty lines (samples) in the file.
    """
    # Check if grep is available
    if shutil.which("grep") is None:
        return _count_jsonl_samples_python(file_path)

    try:
        # Use `grep -c "\S"` to count non-empty lines (excludes trailing empty lines)
        result = subprocess.check_output(["grep", "-c", r"\S", str(file_path)], text=True)
        return int(result.strip())
    except subprocess.CalledProcessError:
        # grep returns exit code 1 if no matches (empty file)
        return 0
    except OSError:
        # Fallback if subprocess fails for any reason
        return _count_jsonl_samples_python(file_path)


def compute_val_check_interval(
    steps_per_epoch: int,
    max_steps: int,
    val_check_interval: Optional[Union[int, float]] = None,
) -> int:
    """
    Compute how often to run validation (in steps).

    This handles the semantic difference between:
    - float <= 1.0: Fraction of epoch (e.g., 0.5 = validate at 50% of each epoch)
    - int or float > 1.0: Absolute step count

    Args:
        steps_per_epoch: Number of gradient steps per epoch.
        max_steps: Maximum training steps.
        val_check_interval: User-provided interval (float for fraction, int for steps).

    Returns:
        Integer step count for validation interval.

    Raises:
        ValueError: If val_check_interval is negative.
    """
    effective_steps = min(steps_per_epoch, max_steps)

    if val_check_interval is None or val_check_interval == 0:
        # Default: validate once per epoch (or at end if max_steps < steps_per_epoch)
        return effective_steps

    if val_check_interval < 0:
        raise ValueError("val_check_interval cannot be negative")

    # Float <= 1.0: interpret as fraction of epoch
    if isinstance(val_check_interval, float) and val_check_interval <= 1.0:
        interval = max(1, int(val_check_interval * steps_per_epoch))
    else:
        # Integer or float > 1.0: treat as absolute step count
        interval = int(val_check_interval)

    # Cap at effective_steps
    interval = min(interval, effective_steps)

    # Ensure validation happens at least once before training ends
    if interval >= max_steps:
        interval = max(1, max_steps - 1)

    return interval


@dataclass
class PreparedDataset:
    """Result of dataset preparation."""

    merged_dir: Path
    train_file: Path
    validation_file: Path
    train_samples: int
    validation_samples: int


def select_dataset_files(paths: list[str]) -> tuple[list[str], list[str]]:
    """
    Pick training and validation files from a dataset's file paths.

    Uses the rule every Customizer backend shares (:mod:`nhx.customization_common.dataset_files`):
    a top-level file matching ``TRAIN_PATTERNS`` (``train*.jsonl``) or a file in a ``TRAIN_DIRS``
    directory (``train/``) is training data, one matching ``VAL_PATTERNS`` (``val*.jsonl``,
    ``dev*.jsonl``) or in a ``VAL_DIRS`` directory (``val/``) is validation data; with neither,
    every top-level JSONL file is training data.

    Args:
        paths: File paths relative to the dataset root, as a fileset lists them.

    Returns:
        Tuple of (training_files, validation_files), as relative paths.

    Raises:
        DatasetFormatError: If no training files can be found.
    """
    train_files, val_files = dataset_files.select_split_files(paths)
    if not train_files:
        raise DatasetFormatError(
            "No training files found. Expected files matching patterns like train*.jsonl or a train/ directory."
        )
    return train_files, val_files


def discover_dataset_files(dataset_path: Path) -> tuple[list[Path], list[Path]]:
    """
    Discover training and validation files with :func:`select_dataset_files`.

    Args:
        dataset_path: Path to the dataset directory, or a single training file.

    Returns:
        Tuple of (training_files, validation_files).

    Raises:
        DatasetFormatError: If no training files can be found.
    """
    dataset_path = Path(dataset_path).resolve()

    if not dataset_path.exists():
        raise DatasetFormatError(f"Dataset path does not exist: {dataset_path}")

    # If path is a file, treat it as the training file
    if dataset_path.is_file():
        logger.info(f"Dataset path is a file, treating as training data: {dataset_path}")
        return [dataset_path], []

    paths = [f.relative_to(dataset_path).as_posix() for f in dataset_path.rglob("*") if f.is_file()]
    try:
        train, val = select_dataset_files(paths)
    except DatasetFormatError as e:
        raise DatasetFormatError(f"{e} Searched {dataset_path}.") from e
    train_files = dataset_files.skip_non_array_json([(dataset_path / path).resolve() for path in train])
    val_files = dataset_files.skip_non_array_json([(dataset_path / path).resolve() for path in val])

    logger.info(f"Discovered {len(train_files)} training file(s): {[f.name for f in train_files]}")
    if val_files:
        logger.info(f"Discovered {len(val_files)} validation file(s): {[f.name for f in val_files]}")
    else:
        logger.info("No validation files found - will auto-split from training data")

    return train_files, val_files


def _merge_files(files: list[Path], output_file: Path) -> int:
    """
    Merge multiple JSONL files into a single file.

    Args:
        files: List of files to merge.
        output_file: Output file path.

    Returns:
        Total number of samples (non-empty lines) in merged file.
    """
    output_file.parent.mkdir(parents=True, exist_ok=True)

    with open(output_file, "w", encoding="utf-8") as out:
        for f in files:
            with open(f, "r", encoding="utf-8") as inp:
                content = inp.read()
                out.write(content)
                # Ensure newline between files
                if content and not content.endswith("\n"):
                    out.write("\n")

    return count_jsonl_samples(output_file)


def _create_val_split(
    train_file: Path,
    output_train: Path,
    output_val: Path,
    val_ratio: float = 0.1,
    seed: int = DEFAULT_SEED,
) -> tuple[int, int]:
    """
    Split a training file into train and validation sets.

    Args:
        train_file: Source training file.
        output_train: Output path for training split.
        output_val: Output path for validation split.
        val_ratio: Fraction of data to use for validation (default: 10%).
        seed: Random seed for reproducible splits (default: 1111).

    Returns:
        Tuple of (train_samples, validation_samples).
    """
    total = count_jsonl_samples(train_file)
    val_size = min(max(1, int(total * val_ratio)), total)

    # Choose validation rows by index up front, so the file is streamed rather than loaded.
    # A local RNG keeps the split deterministic across nodes.
    val_indices = set(random.Random(seed).sample(range(total), val_size))

    output_train.parent.mkdir(parents=True, exist_ok=True)
    output_val.parent.mkdir(parents=True, exist_ok=True)

    # The auto-split path reads and writes the same merged file; write via a temp file then replace.
    in_place = train_file.resolve() == output_train.resolve()
    train_path = output_train.with_name(f"{output_train.name}.tmp") if in_place else output_train

    train_count = val_count = 0
    with (
        open(train_file, "r", encoding="utf-8") as src,
        open(train_path, "w", encoding="utf-8") as train_out,
        open(output_val, "w", encoding="utf-8") as val_out,
    ):
        index = 0
        for line in src:
            if not line.strip():
                continue
            # Re-serialize to ensure valid JSON and consistent formatting
            row = json.dumps(json.loads(line)) + "\n"
            if index in val_indices:
                val_out.write(row)
                val_count += 1
            else:
                train_out.write(row)
                train_count += 1
            index += 1

    if in_place:
        train_path.replace(output_train)

    logger.info(
        f"Created validation split: {train_count} train samples, {val_count} val samples ({val_ratio:.0%} split)"
    )

    return train_count, val_count


def prepare_dataset(
    dataset_path: Path,
    output_dir: Optional[Path] = None,
    val_split_ratio: float = 0.1,
    seed: int = DEFAULT_SEED,
) -> PreparedDataset:
    """
    Prepare dataset for training by discovering, merging, and optionally splitting files.

    This function:
    1. Discovers training and validation files using heuristics
    2. Merges multiple files into single train.jsonl and val.jsonl
    3. Auto-creates validation split if no validation files found
    4. Returns paths to the prepared files

    Args:
        dataset_path: Path to the dataset directory or file.
        output_dir: Directory for merged output (default: dataset_path/merged).
        val_split_ratio: Fraction for auto-split if no validation data (default: 0.1).
        seed: Random seed for reproducible validation splits (default: 1111).

    Returns:
        PreparedDataset with paths to merged files and sample counts.

    Raises:
        DatasetFormatError: If dataset cannot be prepared.
    """
    dataset_path = Path(dataset_path).resolve()

    # Determine output directory
    if output_dir is None:
        if dataset_path.is_file():
            merged_dir = dataset_path.parent / MERGED_DIR
        else:
            merged_dir = dataset_path / MERGED_DIR
    else:
        merged_dir = Path(output_dir).resolve()

    train_output = merged_dir / TRAIN_FILE
    validation_output = merged_dir / VAL_FILE

    # Discover files
    train_files, val_files = discover_dataset_files(dataset_path)
    train_files = dataset_files.as_jsonl(train_files, merged_dir / "train_json")
    val_files = dataset_files.as_jsonl(val_files, merged_dir / "validation_json")

    # Merge training files
    if len(train_files) == 1 and not val_files:
        # Single file, no validation - need to split
        logger.info("Single training file with no validation data - creating split")
        train_samples, validation_samples = _create_val_split(
            train_files[0],
            train_output,
            validation_output,
            val_ratio=val_split_ratio,
            seed=seed,
        )
    else:
        # Merge training files
        train_samples = _merge_files(train_files, train_output)
        logger.info(f"Merged {len(train_files)} training file(s) → {train_output} ({train_samples} samples)")

        if val_files:
            # Merge validation files
            validation_samples = _merge_files(val_files, validation_output)
            logger.info(
                f"Merged {len(val_files)} validation file(s) → {validation_output} ({validation_samples} samples)"
            )
        else:
            # Auto-split from merged training file
            logger.info("No validation files - creating split from merged training data")
            # Read merged, split, re-write
            train_samples, validation_samples = _create_val_split(
                train_output,
                train_output,
                validation_output,
                val_ratio=val_split_ratio,
                seed=seed,
            )

    return PreparedDataset(
        merged_dir=merged_dir,
        train_file=train_output,
        validation_file=validation_output,
        train_samples=train_samples,
        validation_samples=validation_samples,
    )
