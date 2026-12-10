# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Load and query ``assets_manifest.json`` for customizer E2E tooling."""

import json
import os
import sys
from pathlib import Path
from typing import Any

_MANIFEST_PATH = Path(__file__).with_name("assets_manifest.json")


def manifest_path() -> Path:
    return _MANIFEST_PATH


def repo_root() -> Path:
    return _MANIFEST_PATH.resolve().parents[2]


def load() -> dict[str, Any]:
    with _MANIFEST_PATH.open(encoding="utf-8") as handle:
        return json.load(handle)


def s3_bucket(manifest: dict[str, Any] | None = None) -> str:
    return os.environ.get("S3_BUCKET", (manifest or load())["s3"]["bucket"])


def generation_config(manifest: dict[str, Any] | None = None, *, repo_root_dir: Path | None = None) -> dict[str, Any]:
    manifest = manifest or load()
    cfg = manifest["generation"]
    root = repo_root_dir or repo_root()
    output_dir = Path(cfg["output_dir"])
    if not output_dir.is_absolute():
        output_dir = root / output_dir
    return {
        "seed": int(cfg["seed"]),
        "training_size": int(cfg["training_size"]),
        "validation_size": int(cfg["validation_size"]),
        "output_dir": output_dir,
    }


def model_ignore_globs(manifest: dict[str, Any] | None = None) -> str:
    return str((manifest or load())["model_ignore_globs"])


def iter_models(manifest: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    return list((manifest or load())["models"])


def local_only_formats(manifest: dict[str, Any] | None = None) -> set[str]:
    """Dataset output formats not yet published to S3 (``"s3_published": false``)."""
    formats: set[str] = set()
    for dataset in (manifest or load())["datasets"].values():
        if dataset.get("s3_published", True) is False:
            formats.update(dataset["outputs"])
    return formats


def select(names: str, manifest: dict[str, Any] | None = None) -> tuple[list[str], list[dict[str, Any]]]:
    """The datasets (manifest keys) and models (``s3_folder``) named in comma-separated ``names``.

    An empty ``names`` selects every dataset and model; text with no names in it (``","``, spaces) is an error,
    as the publisher would take it for a selection. A name that is neither is an error, so a typo cannot publish
    nothing, and so is a dataset marked ``"s3_published": false``, which stays local.
    """
    manifest = manifest or load()
    datasets, models = list(manifest["datasets"]), iter_models(manifest)
    wanted = [name.strip() for name in names.split(",") if name.strip()]
    if not wanted:
        if names:
            raise ValueError(f"selection {names!r} names no dataset or model")
        return datasets, models
    unknown = sorted(set(wanted) - set(datasets) - {model["s3_folder"] for model in models})
    if unknown:
        raise ValueError(f"unknown dataset or model in selection: {', '.join(unknown)}")
    local_only = sorted(
        d for d in wanted if d in datasets and manifest["datasets"][d].get("s3_published", True) is False
    )
    if local_only:
        raise ValueError(f"not published to S3 (s3_published: false): {', '.join(local_only)}")
    return [d for d in datasets if d in wanted], [m for m in models if m["s3_folder"] in wanted]


def print_publish_settings(repo_root_dir: Path) -> None:
    """Print bucket, dataset output dir, and model ignore globs for publish_assets_to_s3.sh."""
    manifest = load()
    cfg = generation_config(manifest, repo_root_dir=repo_root_dir)
    print(s3_bucket(manifest), cfg["output_dir"], model_ignore_globs(manifest))


def print_models(names: str = "") -> None:
    """Print s3_folder and hf_repo tab-separated, one selected model per line."""
    for model in select(names)[1]:
        print(f"{model['s3_folder']}\t{model['hf_repo']}")


def print_dataset_formats(names: str = "") -> None:
    """Print dataset key and output format tab-separated, one line per output of each selected dataset."""
    manifest = load()
    for dataset in select(names, manifest)[0]:
        for output in manifest["datasets"][dataset]["outputs"]:
            print(f"{dataset}\t{output}")


def print_local_only_formats() -> None:
    """Print the output formats of datasets marked ``"s3_published": false``, one per line."""
    for output in sorted(local_only_formats()):
        print(output)


def main() -> int:
    usage = (
        "usage: assets_manifest.py publish-settings <repo_root> | models [names] | dataset-formats [names]"
        " | local-only-formats"
    )
    if len(sys.argv) < 2:
        raise SystemExit(usage)

    command, names = sys.argv[1], ",".join(sys.argv[2:])
    try:
        if command == "publish-settings":
            if len(sys.argv) != 3:
                raise SystemExit("usage: assets_manifest.py publish-settings <repo_root>")
            print_publish_settings(Path(sys.argv[2]))
        elif command == "models":
            print_models(names)
        elif command == "dataset-formats":
            print_dataset_formats(names)
        elif command == "local-only-formats":
            print_local_only_formats()
        else:
            raise SystemExit(f"unknown command: {command}\n{usage}")
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
