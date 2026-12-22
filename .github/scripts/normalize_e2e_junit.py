# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///

# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Copy a JUnit report with stable test names for Datadog."""

import argparse
import re
import xml.etree.ElementTree as ET
from pathlib import Path

# e2e/services_pool.py uses the first 12 lowercase hex digits of the pool config hash.
POOL_SUFFIX = re.compile(r"@e2e-pool-[0-9a-f]{12}\Z")


def normalize_report(source: Path, destination: Path) -> None:
    report = ET.parse(source)
    for case in report.iter("testcase"):
        name = case.get("name")
        if name is not None:
            case.set("name", POOL_SUFFIX.sub("", name))
    report.write(destination, encoding="utf-8", xml_declaration=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="original pytest JUnit report")
    parser.add_argument("destination", type=Path, help="normalized JUnit report for Datadog")
    args = parser.parse_args()
    normalize_report(args.source, args.destination)


if __name__ == "__main__":
    main()
