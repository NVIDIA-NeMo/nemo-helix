# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Split a filter that ANDs in a single ``$or`` into one filter per ``$or`` branch.

An ordered, limited query whose filter contains an ``$or`` cannot stop early on any one index: the
branches are answered by different indexes, so the planner falls back to walking the ordering index
and testing the filter on every row. When few rows match (a quiet workspace) that is a scan of
everything. Answering each branch on its own lets each use the index that suits it; the caller then
merges the branches' ids.
"""

from nhx.common.api.filter import FilterOperation, FilterOperator, LogicalOperation


def _conjuncts(operation: FilterOperation) -> list[FilterOperation]:
    """The operands ANDed together by ``operation``, looking through nested ``$and``."""
    if isinstance(operation, LogicalOperation) and operation.operator == FilterOperator.AND:
        return [leaf for operand in operation.operations for leaf in _conjuncts(operand)]
    return [operation]


def split_or_branches(filter_op: FilterOperation | None) -> list[FilterOperation] | None:
    """Return one filter per ``$or`` branch, or ``None`` when the filter has no single ``$or`` to split.

    Only ``<conditions> AND (a OR b OR ...)`` is split, where the ``$or`` appears exactly once at the
    top level of the conjunction. Each returned filter is ``<conditions> AND <branch>``; their union
    matches exactly the rows ``filter_op`` matches. Anything else (no ``$or``, several, or one nested
    under ``$not``) is left to the caller's single query.
    """
    if filter_op is None:
        return None
    conjuncts = _conjuncts(filter_op)
    ors = [
        index
        for index, operand in enumerate(conjuncts)
        if isinstance(operand, LogicalOperation) and operand.operator == FilterOperator.OR
    ]
    if len(ors) != 1:
        return None
    or_operation = conjuncts[ors[0]]
    assert isinstance(or_operation, LogicalOperation)
    if len(or_operation.operations) < 2:
        return None
    rest = [operand for index, operand in enumerate(conjuncts) if index != ors[0]]
    return [
        LogicalOperation(operator=FilterOperator.AND, operations=[*rest, branch]) for branch in or_operation.operations
    ]
