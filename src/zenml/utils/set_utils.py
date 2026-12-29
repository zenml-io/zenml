#  Copyright (c) ZenML GmbH 2026. All Rights Reserved.
#
#  Licensed under the Apache License, Version 2.0 (the "License");
#  you may not use this file except in compliance with the License.
#  You may obtain a copy of the License at:
#
#       https://www.apache.org/licenses/LICENSE-2.0
#
#  Unless required by applicable law or agreed to in writing, software
#  distributed under the License is distributed on an "AS IS" BASIS,
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express
#  or implied. See the License for the specific language governing
#  permissions and limitations under the License.
"""Utility functions for sets."""

from typing import AbstractSet, Any, List, Tuple, Union


class _SortedSet(List[Any]):
    """The items of a set in a stable order, printed like the original set."""

    def __init__(self, value: AbstractSet[Any]) -> None:
        """Initialize the sorted set.

        Args:
            value: The non-empty set to sort.
        """
        super().__init__(sorted(map(_sort_sets, value), key=_sort_key))
        self._type = type(value)

    def __repr__(self) -> str:
        """String representation of the sorted set.

        Returns:
            The representation that Python uses for sets, with sorted items.
        """
        items = f"{{{', '.join(map(repr, self))}}}"
        return (
            items if self._type is set else f"{self._type.__name__}({items})"
        )


def _is_number(value: Any) -> bool:
    """Check whether a value is a number other than NaN.

    NaN does not compare and its hash depends on its memory address.

    Args:
        value: The value to check.

    Returns:
        Whether the value is a number other than NaN.
    """
    return isinstance(value, (int, float)) and value == value


def _has_fixed_hash(value: Any) -> bool:
    """Check whether a value consists of numbers only.

    Args:
        value: The value to check.

    Returns:
        Whether the value has the same hash in every process.
    """
    if isinstance(value, (tuple, frozenset)):
        return all(_has_fixed_hash(item) for item in value)
    return _is_number(value)


def _sort_key(item: Any) -> Tuple[int, Union[int, float], str]:
    """Sort key that defines a total order for items of different types.

    Args:
        item: The set item.

    Returns:
        The sort key.
    """
    if _is_number(item):
        return 0, item, ""
    if isinstance(item, str):
        return 1, 0, item
    return 2, 0, repr(item)


def _sort_sets(value: Any) -> Any:
    """Recursive implementation of `sort_sets`.

    Args:
        value: The value in which to replace the sets.

    Returns:
        The value with sorted lists instead of sets.
    """
    if isinstance(value, (set, frozenset)):
        if all(_has_fixed_hash(item) for item in value):
            return value
        return _SortedSet(value)

    if isinstance(value, dict):
        sorted_values = [_sort_sets(item) for item in value.values()]
        if any(a is not b for a, b in zip(sorted_values, value.values())):
            return dict(zip(value, sorted_values))
    elif isinstance(value, (list, tuple)):
        sorted_items = [_sort_sets(item) for item in value]
        if any(a is not b for a, b in zip(sorted_items, value)):
            return (
                sorted_items
                if isinstance(value, list)
                else tuple(sorted_items)
            )

    return value


def sort_sets(value: Any) -> Any:
    """Replace sets that have a random order with lists in a stable order.

    Python iterates over sets of strings in a different order in each process.
    Built-in containers are searched recursively. Sets that only hold numbers
    are kept to not invalidate existing cache keys. Values without a set to
    sort, and values that contain themselves, are returned unchanged.

    Args:
        value: The value in which to replace the sets.

    Returns:
        The value with sorted lists instead of sets. The string representation
        of these lists is the one of the original set.
    """
    try:
        return _sort_sets(value)
    except RecursionError:
        return value
