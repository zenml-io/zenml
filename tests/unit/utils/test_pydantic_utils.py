#  Copyright (c) ZenML GmbH 2022. All Rights Reserved.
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

import gc
import inspect
import sys
import types
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, Optional

import pytest
from pydantic import BaseModel, ConfigDict, ValidationError

from zenml.utils import pydantic_utils


def test_update_model_works():
    """Tests that updating a Pydantic model using our util function works."""

    class TestModel(BaseModel):
        a: int
        b: int

    original = TestModel(a=1, b=2)
    update = TestModel(a=3, b=4)
    updated = pydantic_utils.update_model(original, update)
    assert updated.a == 3
    assert updated.b == 4


def test_update_model_works_for_exclude_unset():
    """Tests that updating a Pydantic model using our util function works."""

    class TestModel(BaseModel):
        a: int
        b: Optional[int] = None

    original = TestModel(a=1, b=2)
    update = TestModel(a=3)
    updated = pydantic_utils.update_model(original, update)
    assert updated.a == 3
    assert updated.b == 2


def test_update_model_works_with_dict():
    """Tests that updating a Pydantic model using our util function works."""

    class TestModel(BaseModel):
        a: int
        b: int

    original = TestModel(a=1, b=2)
    update = {"a": 3, "b": 4}
    updated = pydantic_utils.update_model(original, update)
    assert updated.a == 3
    assert updated.b == 4


def test_update_model_works_recursively():
    """Tests that updating a Pydantic model using our util function works."""

    class TestModel(BaseModel):
        a: int
        b: Dict[str, Dict[str, str]]

    original = TestModel(a=1, b={"c": {"d": "e"}})
    update = TestModel(a=3, b={"c": {"d": "f"}})
    updated = pydantic_utils.update_model(original, update, recursive=True)
    assert updated.a == 3
    assert updated.b["c"]["d"] == "f"


def test_update_model_works_with_dict_none_exclusion():
    """'None' values in the update dictionary get removed if specified."""

    class TestModel(BaseModel):
        a: int
        b: Optional[int] = None

    # Case: when exclude_none is True
    original = TestModel(a=1, b=2)
    update = {"a": 3, "b": None}
    updated = pydantic_utils.update_model(original, update, exclude_none=True)
    assert updated.a == 3
    assert updated.b == 2

    # Case: when exclude_none is False
    original2 = TestModel(a=1, b=2)
    update2 = {"a": 3, "b": None}
    updated2 = pydantic_utils.update_model(
        original2, update2, exclude_none=False
    )
    assert updated2.a == 3
    assert updated2.b is None


def test_update_model_works_with_model_none_exclusion():
    """'None' values in the update model get removed if specified"""

    class TestModel(BaseModel):
        a: int
        b: Optional[int] = None

    # Case: when exclude_none is True
    original = TestModel(a=1, b=2)
    update = TestModel(a=3, b=None)
    updated = pydantic_utils.update_model(original, update, exclude_none=True)
    assert updated.a == 3
    assert updated.b == 2

    # Case: when exclude_none is False
    original2 = TestModel(a=1, b=2)
    update2 = TestModel(a=3, b=None)
    updated2 = pydantic_utils.update_model(
        original2, update2, exclude_none=False
    )
    assert updated2.a == 3
    assert updated2.b is None


def test_template_generator_works():
    """Tests that the template generator works."""

    class ChildTestModel(BaseModel):
        c: int
        d: str

    class TestModel(BaseModel):
        a: int
        b: ChildTestModel

    template = pydantic_utils.TemplateGenerator(TestModel).run()
    assert template == {"a": "int", "b": {"c": "int", "d": "str"}}


def test_yaml_serialization_mixin(tmp_path):
    """Tests that the yaml serialization mixin works."""

    class Model(pydantic_utils.YAMLSerializationMixin):
        b: str
        a: int

    model = Model(a=1, b="b")

    assert model.yaml() == "b: b\na: 1\n"
    assert model.yaml(sort_keys=True) == "a: 1\nb: b\n"

    yaml_path = tmp_path / "test.yaml"
    yaml_path.write_text(model.yaml())

    assert Model.from_yaml(str(yaml_path)) == model


def test_validate_function_args_expands_variadic_keyword_arguments():
    """Tests that the validate_function_args function expands variadic keyword
    arguments."""

    def f(a: int, **kwargs: int) -> None:
        pass

    validated = pydantic_utils.validate_function_args(f, None, 1, b="2", c=3)
    assert validated == {"a": 1, "b": 2, "c": 3}


def test_create_parameter_model_uses_override_defaults():
    """Tests that parameter model defaults can be overridden."""

    def f(a: int, b: str = "default") -> None:
        pass

    model = pydantic_utils.create_parameter_model(
        model_name="TestParameters",
        parameters=inspect.signature(f).parameters,
        default_values={"a": 1},
    )
    schema = model.model_json_schema()

    assert schema["additionalProperties"] is False
    assert schema["properties"]["a"]["default"] == 1
    assert schema["properties"]["b"]["default"] == "default"
    assert "a" not in schema.get("required", [])


def test_create_parameter_model_uses_aliases_for_private_parameter_names():
    """Tests that underscored parameter names remain valid model fields."""

    def f(_a: int) -> None:
        pass

    model = pydantic_utils.create_parameter_model(
        model_name="TestParameters",
        parameters=inspect.signature(f).parameters,
    )
    validated = model.model_validate({"_a": "1"})
    schema = model.model_json_schema()

    assert validated.model_dump() == {"_a": 1}
    assert "_a" in schema["properties"]


def test_validate_function_args_caches_signature_and_validator(monkeypatch):
    """Tests that repeated calls reuse the cached signature and validator."""
    from zenml.steps import utils as step_utils

    resolve_calls = 0
    original_resolve_signature = step_utils.resolve_function_signature

    def counting_resolve_signature(func):
        nonlocal resolve_calls
        resolve_calls += 1
        return original_resolve_signature(func)

    monkeypatch.setattr(
        step_utils, "resolve_function_signature", counting_resolve_signature
    )

    def f(a: int, b: str = "x") -> None:
        pass

    config = ConfigDict(arbitrary_types_allowed=True)
    first = pydantic_utils.validate_function_args(f, config, "1", b="hello")
    second = pydantic_utils.validate_function_args(f, config, 2)

    assert first == {"a": 1, "b": "hello"}
    assert second == {"a": 2, "b": "x"}
    assert first is not second
    assert resolve_calls == 1

    with pytest.raises(ValidationError):
        pydantic_utils.validate_function_args(f, config, "not-an-int")


def test_validate_function_args_separates_configs_and_fallbacks():
    """Tests distinct ConfigDicts, unhashable configs, and non-weakrefs."""

    def f(a: int) -> None:
        pass

    assert pydantic_utils.validate_function_args(
        f, ConfigDict(strict=False), "42"
    ) == {"a": 42}
    with pytest.raises(ValidationError):
        pydantic_utils.validate_function_args(
            f, ConfigDict(strict=True), "42"
        )

    unhashable_config = ConfigDict(plugin_settings={"nested": [1, 2]})
    assert pydantic_utils.validate_function_args(f, unhashable_config, "7") == {
        "a": 7
    }

    class NonWeakrefableCallable:
        __slots__ = ()

        def __call__(self, a: int) -> None:
            pass

    callable_obj = NonWeakrefableCallable()
    assert pydantic_utils.validate_function_args(callable_obj, None, "9") == {
        "a": 9
    }


def test_validate_function_args_thread_safe_and_gc_friendly():
    """Tests concurrent validation and WeakKeyDictionary garbage collection."""

    def f(a: int, b: int = 0) -> None:
        pass

    def worker(i: int) -> Dict[str, int]:
        return pydantic_utils.validate_function_args(
            f, None, str(i), b=str(i + 1)
        )

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(worker, range(64)))

    assert results == [{"a": i, "b": i + 1} for i in range(64)]

    def make_temp_fn():
        def temp(x: int) -> None:
            pass

        return temp

    temp_fn = make_temp_fn()
    temp_fn_id = id(temp_fn)
    pydantic_utils.validate_function_args(temp_fn, None, "5")
    assert temp_fn_id in pydantic_utils._VALIDATE_FUNCTION_ARGS_CACHE

    del temp_fn
    gc.collect()
    assert temp_fn_id not in pydantic_utils._VALIDATE_FUNCTION_ARGS_CACHE


@pytest.mark.parametrize(
    ("definition", "valid_value", "invalid_value"),
    [
        (
            "def fn(value: 'Expected') -> None:\n    pass\n",
            42,
            "not-an-int",
        ),
        (
            (
                "from __future__ import annotations\n"
                "def fn(value: Expected) -> None:\n"
                "    pass\n"
            ),
            42,
            "not-an-int",
        ),
        (
            (
                "from __future__ import annotations\n"
                "def fn(value: list[Expected]) -> None:\n"
                "    pass\n"
            ),
            [1, 2],
            ["not-an-int"],
        ),
        (
            (
                "from __future__ import annotations\n"
                "from typing import Annotated\n"
                "def fn(value: Annotated[Expected, 'm']) -> None:\n"
                "    pass\n"
            ),
            42,
            "not-an-int",
        ),
        (
            (
                "from typing import ForwardRef\n"
                "def fn(value: ForwardRef('Expected')) -> None:\n"
                "    pass\n"
            ),
            42,
            "not-an-int",
        ),
    ],
)
def test_validate_function_args_skips_caching_unresolved_forward_ref(
    monkeypatch: pytest.MonkeyPatch,
    definition: str,
    valid_value,
    invalid_value,
) -> None:
    """Verify unresolved forward refs are not cached as `Any`."""
    module_name = "_zenml_forward_ref_test_mod"
    module = types.ModuleType(module_name)
    monkeypatch.setitem(sys.modules, module_name, module)
    module.__dict__["__name__"] = module_name
    exec(definition, module.__dict__)
    fn = module.__dict__["fn"]
    config = ConfigDict(arbitrary_types_allowed=True)

    # Before Expected is bound, fallback to Any accepts non-numeric input.
    result = pydantic_utils.validate_function_args(fn, config, invalid_value)
    assert result == {"value": invalid_value}
    assert id(fn) not in pydantic_utils._VALIDATE_FUNCTION_ARGS_CACHE

    module.__dict__["Expected"] = int

    with pytest.raises(ValidationError):
        pydantic_utils.validate_function_args(fn, config, invalid_value)

    validated = pydantic_utils.validate_function_args(fn, config, valid_value)
    assert validated == {"value": valid_value}
    assert id(fn) in pydantic_utils._VALIDATE_FUNCTION_ARGS_CACHE


def test_validate_function_args_caches_any_alias_and_bounds_configs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify `Any` aliases still cache and config cache keys stay bounded."""
    module_name = "_zenml_any_alias_test_mod"
    module = types.ModuleType(module_name)
    monkeypatch.setitem(sys.modules, module_name, module)
    module.__dict__["__name__"] = module_name
    exec(
        (
            "from __future__ import annotations\n"
            "from typing import Any as TAny\n"
            "def fn(value: TAny) -> None:\n"
            "    pass\n"
        ),
        module.__dict__,
    )
    fn = module.__dict__["fn"]
    assert pydantic_utils.validate_function_args(fn, None, "ok") == {
        "value": "ok"
    }
    assert id(fn) in pydantic_utils._VALIDATE_FUNCTION_ARGS_CACHE

    assert pydantic_utils._make_config_cache_key(
        ConfigDict(strict=True)
    ) != pydantic_utils._make_config_cache_key(
        ConfigDict(strict=1)  # type: ignore[typeddict-item]
    )

    for i in range(pydantic_utils._MAX_CONFIGS_PER_FUNC + 5):
        pydantic_utils.validate_function_args(
            fn, ConfigDict(title=f"cfg_{i}"), "ok"
        )
    entry = pydantic_utils._VALIDATE_FUNCTION_ARGS_CACHE[id(fn)]
    assert len(entry.validators) <= pydantic_utils._MAX_CONFIGS_PER_FUNC


def test_validate_function_args_invalidates_rebound_type_alias(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rebinding a previously resolved alias invalidates the cached entry."""
    module_name = "_zenml_rebind_alias_test_mod"
    module = types.ModuleType(module_name)
    monkeypatch.setitem(sys.modules, module_name, module)
    module.__dict__["__name__"] = module_name
    module.__dict__["Expected"] = int
    exec(
        (
            "from __future__ import annotations\n"
            "def fn(value: Expected) -> None:\n"
            "    pass\n"
        ),
        module.__dict__,
    )
    fn = module.__dict__["fn"]
    config = ConfigDict(strict=True)

    assert pydantic_utils.validate_function_args(fn, config, 1) == {"value": 1}
    with pytest.raises(ValidationError):
        pydantic_utils.validate_function_args(fn, config, "hello")

    module.__dict__["Expected"] = str
    assert pydantic_utils.validate_function_args(fn, config, "hello") == {
        "value": "hello"
    }
    with pytest.raises(ValidationError):
        pydantic_utils.validate_function_args(fn, config, 1)


def test_validate_function_args_invalidates_updated_annotations() -> None:
    """Updating `__annotations__` or `__signature__` invalidates the cache."""

    def fn(value: int) -> None:
        pass

    config = ConfigDict(strict=True)
    assert pydantic_utils.validate_function_args(fn, config, 1) == {"value": 1}

    fn.__annotations__["value"] = str
    assert pydantic_utils.validate_function_args(fn, config, "hello") == {
        "value": "hello"
    }
    with pytest.raises(ValidationError):
        pydantic_utils.validate_function_args(fn, config, 1)

    fn.__signature__ = inspect.Signature(  # type: ignore[attr-defined]
        [
            inspect.Parameter(
                "value",
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                annotation=float,
            )
        ]
    )
    assert pydantic_utils.validate_function_args(fn, config, 1.5) == {
        "value": 1.5
    }
    with pytest.raises(ValidationError):
        pydantic_utils.validate_function_args(fn, config, "hello")


def test_validate_function_args_distinguishes_equal_callables() -> None:
    """Distinct callable instances that compare equal do not collide."""

    class EqualCallable:
        def __init__(self, key: str, kind: type) -> None:
            self.key = key
            self.__signature__ = inspect.Signature(
                [
                    inspect.Parameter(
                        "value",
                        inspect.Parameter.POSITIONAL_OR_KEYWORD,
                        annotation=kind,
                    )
                ]
            )

        def __call__(self, value: object) -> None:
            pass

        def __eq__(self, other: object) -> bool:
            return isinstance(other, EqualCallable) and self.key == other.key

        def __hash__(self) -> int:
            return hash(self.key)

    c1 = EqualCallable("same", int)
    c2 = EqualCallable("same", str)
    assert c1 == c2 and c1 is not c2

    config = ConfigDict(strict=True)
    assert pydantic_utils.validate_function_args(c1, config, 1) == {"value": 1}
    assert pydantic_utils.validate_function_args(c2, config, "hello") == {
        "value": "hello"
    }
    with pytest.raises(ValidationError):
        pydantic_utils.validate_function_args(c1, config, "hello")
    with pytest.raises(ValidationError):
        pydantic_utils.validate_function_args(c2, config, 1)
