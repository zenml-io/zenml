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

from collections import OrderedDict
from string import ascii_lowercase
from uuid import UUID

import pytest

from zenml.utils.set_utils import sort_sets

LETTERS = list(ascii_lowercase)


@pytest.mark.parametrize(
    "value, expected",
    [
        (set(LETTERS), LETTERS),
        (frozenset(LETTERS), LETTERS),
        ({10, 9, 2.5, -1, "a"}, [-1, 2.5, 9, 10, "a"]),
        (
            {None, "1", 1, ("b", 1), ("a", 2), UUID(int=1), "a"},
            [1, "1", "a", ("a", 2), ("b", 1), None, UUID(int=1)],
        ),
        (
            {frozenset(LETTERS), frozenset({"b", "a"}), frozenset()},
            [frozenset(), LETTERS, ["a", "b"]],
        ),
        ({"b": [(set(LETTERS), 1)], "a": 2}, {"b": [(LETTERS, 1)], "a": 2}),
    ],
)
def test_sort_sets(value, expected):
    """Tests that sets are replaced by lists in a stable order."""
    assert sort_sets(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        None,
        "b",
        ["b", "a", ("d", ["c"])],
        {"b": 1, "a": {"z": [3, 1]}},
        OrderedDict(b=1, a=2),
        set(),
        {2023, 2024, 2025},
        frozenset({True, 2.5, -1}),
        {"a": [{(2, 1), frozenset({8, 0})}]},
    ],
)
def test_sort_sets_keeps_values_with_a_fixed_order(value):
    """Tests that values without a set to sort keep their cache key."""
    assert sort_sets(value) is value


def test_sort_sets_keeps_values_that_contain_themselves():
    """Tests that values that contain themselves do not raise an error."""
    value = {"set": set(LETTERS)}
    value["self"] = [value]

    assert sort_sets(value) is value


@pytest.mark.parametrize(
    "value, expected",
    [
        ({"b", "a", 3}, "{3, 'a', 'b'}"),
        (frozenset({"b", "a"}), "frozenset({'a', 'b'})"),
        ([{"b", "a"}], "[{'a', 'b'}]"),
    ],
)
def test_sorted_sets_are_printed_as_sets(value, expected):
    """Tests that sorted sets can be told apart from lists when printed."""
    assert str(sort_sets(value)) == expected
