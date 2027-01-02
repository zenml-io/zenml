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
"""Utilities for pydantic models."""

import ast
import inspect
import json
import threading
import weakref
from collections import deque
from dataclasses import dataclass
from json.decoder import JSONDecodeError
from types import GeneratorType
from typing import (
    Any,
    Callable,
    Dict,
    ForwardRef,
    Mapping,
    Optional,
    Tuple,
    Type,
    TypeVar,
    Union,
    cast,
)

import yaml
from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    PlainValidator,
    TypeAdapter,
    ValidationInfo,
    WrapValidator,
    create_model,
    validate_call,
)
from pydantic._internal import _repr as pydantic_repr
from pydantic.fields import FieldInfo

from zenml.logger import get_logger
from zenml.utils import dict_utils, typing_utils, yaml_utils
from zenml.utils.json_utils import pydantic_encoder

logger = get_logger(__name__)

M = TypeVar("M", bound="BaseModel")


def sequence_like(v: Any) -> bool:
    """Check if a value is a non-string sequence-like container.

    Carried over from pydantic v1
    (https://github.com/pydantic/pydantic/blob/v1.10.14/pydantic/utils.py)
    so we don't depend on the `pydantic.v1` compatibility shim.

    Args:
        v: The value to check.

    Returns:
        Whether the value is a list, tuple, set, frozenset, generator,
        or deque.
    """
    return isinstance(v, (list, tuple, set, frozenset, GeneratorType, deque))


def update_model(
    original: M,
    update: Union["BaseModel", Dict[str, Any]],
    recursive: bool = True,
    exclude_none: bool = False,
) -> M:
    """Updates a pydantic model.

    Args:
        original: The model to update.
        update: The update values.
        recursive: If `True`, dictionary values will be updated recursively.
        exclude_none: If `True`, `None` values in the update will be removed.

    Returns:
        The updated model.
    """
    if isinstance(update, Dict):
        if exclude_none:
            update_dict = dict_utils.remove_none_values(
                update, recursive=recursive
            )
        else:
            update_dict = update
    else:
        update_dict = update.model_dump(
            exclude_unset=True, exclude_none=exclude_none
        )

    original_dict = original.model_dump(exclude_unset=True)
    if recursive:
        values = dict_utils.recursive_update(original_dict, update_dict)
    else:
        values = {**original_dict, **update_dict}

    return original.__class__.model_validate(values)


def get_json_schema_for_type(value_type: Any) -> Dict[str, Any]:
    """Get a JSON schema for a Python type using Pydantic.

    Args:
        value_type: Type annotation for which to get the JSON schema.

    Returns:
        JSON schema dictionary.

    Raises:
        ValueError: If the input value is not supported by Pydantic schema
            generation.
    """
    try:
        return TypeAdapter(value_type).json_schema()
    except Exception as e:
        raise ValueError(
            f"Unsupported type `{value_type}`. Only JSON-serializable "
            "types are supported. See the above pydantic error for more "
            "details."
        ) from e


def create_parameter_model(
    model_name: str,
    parameters: Mapping[str, inspect.Parameter],
    default_values: Optional[Mapping[str, Any]] = None,
    config: Optional[ConfigDict] = None,
) -> Type[BaseModel]:
    """Creates a Pydantic model from function parameters.

    Args:
        model_name: Name of the generated model.
        parameters: Mapping of parameter names to function parameters.
        default_values: Optional override defaults keyed by parameter name.
        config: Optional Pydantic config for the generated model.

    Returns:
        A Pydantic model representing the provided parameters.
    """
    fields: Dict[str, Any] = {}
    default_values = default_values or {}

    for name, parameter in parameters.items():
        field_name = name
        if name in default_values:
            default_value = default_values[name]
        elif parameter.default is not inspect.Parameter.empty:
            default_value = parameter.default
        else:
            default_value = ...

        if name.startswith("_"):
            # Pydantic treats field names starting with an underscore as
            # private attributes, so we use a sanitized field name with an
            # alias.
            field_name = name.lstrip("_")
            while field_name in fields:
                field_name = field_name + "_"

            default_value = FieldInfo(
                default=default_value,
                validation_alias=name,
                serialization_alias=name,
            )

        fields[field_name] = (parameter.annotation, default_value)

    model_config = ConfigDict(extra="forbid")
    if config:
        model_config.update(config)
    model_config["serialize_by_alias"] = True

    fields["__config__"] = model_config
    return create_model(model_name, **fields)


class TemplateGenerator:
    """Class to generate templates for pydantic models or classes."""

    def __init__(
        self, instance_or_class: Union[BaseModel, Type[BaseModel]]
    ) -> None:
        """Initializes the template generator.

        Args:
            instance_or_class: The pydantic model or model class for which to
                generate a template.
        """
        self.instance_or_class = instance_or_class

    def run(self) -> Dict[str, Any]:
        """Generates the template.

        Returns:
            The template dictionary.
        """
        if isinstance(self.instance_or_class, BaseModel):
            template = self._generate_template_for_model(
                self.instance_or_class
            )
        else:
            template = self._generate_template_for_model_class(
                self.instance_or_class
            )

        # Convert to json in an intermediate step, so we can leverage Pydantic's
        # encoder to support types like UUID and datetime
        json_string = json.dumps(template, default=pydantic_encoder)
        return cast(Dict[str, Any], json.loads(json_string))

    def _generate_template_for_model(self, model: BaseModel) -> Dict[str, Any]:
        """Generates a template for a pydantic model.

        Args:
            model: The model for which to generate the template.

        Returns:
            The model template.
        """
        template = self._generate_template_for_model_class(model.__class__)

        for name in model.model_fields_set:
            value = getattr(model, name)
            template[name] = self._generate_template_for_value(value)

        return template

    def _generate_template_for_model_class(
        self,
        model_class: Type[BaseModel],
    ) -> Dict[str, Any]:
        """Generates a template for a pydantic model class.

        Args:
            model_class: The model class for which to generate the template.

        Returns:
            The model class template.
        """
        template: Dict[str, Any] = {}

        for name, field in model_class.model_fields.items():
            annotation = field.annotation

            if annotation is not None:
                if self._is_model_class(annotation):
                    template[name] = self._generate_template_for_model_class(
                        annotation
                    )

                elif typing_utils.is_optional(
                    annotation
                ) and self._is_model_class(
                    typing_utils.get_args(annotation)[0]
                ):
                    template[name] = self._generate_template_for_model_class(
                        typing_utils.get_args(annotation)[0]
                    )
                else:
                    template[name] = pydantic_repr.display_as_type(annotation)

        return template

    def _generate_template_for_value(self, value: Any) -> Any:
        """Generates a template for an arbitrary value.

        Args:
            value: The value for which to generate the template.

        Returns:
            The value template.
        """
        if isinstance(value, Dict):
            return {
                k: self._generate_template_for_value(v)
                for k, v in value.items()
            }
        elif sequence_like(value):
            return [self._generate_template_for_value(v) for v in value]
        elif isinstance(value, BaseModel):
            return self._generate_template_for_model(value)
        else:
            return value

    @staticmethod
    def _is_model_class(value: Any) -> bool:
        """Checks if the given value is a pydantic model class.

        Args:
            value: The value to check.

        Returns:
            If the value is a pydantic model class.
        """
        return isinstance(value, type) and issubclass(value, BaseModel)


class YAMLSerializationMixin(BaseModel):
    """Class to serialize/deserialize pydantic models to/from YAML."""

    def yaml(self, sort_keys: bool = False, **kwargs: Any) -> str:
        """YAML string representation..

        Args:
            sort_keys: Whether to sort the keys in the YAML representation.
            **kwargs: Kwargs to pass to the pydantic model_dump(...) method.

        Returns:
            YAML string representation.
        """
        dict_ = json.loads(
            json.dumps(
                self.model_dump(mode="json", **kwargs), sort_keys=sort_keys
            )
        )
        return yaml.dump(dict_, sort_keys=sort_keys)

    @classmethod
    def from_yaml(cls: Type[M], path: str) -> M:
        """Creates an instance from a YAML file.

        Args:
            path: Path to a YAML file.

        Returns:
            The model instance.
        """
        dict_ = yaml_utils.read_yaml(path)
        return cls.model_validate(dict_)


_MISSING: Any = object()
_MAX_CONFIGS_PER_FUNC = 16
_ConfigCacheKey = Tuple[Tuple[str, Type[Any], Any], ...]
_ValidatedCallable = Callable[..., Tuple[Tuple[Any, ...], Dict[str, Any]]]


@dataclass(frozen=True)
class _SignatureFingerprint:
    """Snapshot of callable metadata that affects resolved validation."""

    func_signature: Any
    func_wrapped: Any
    unwrapped_signature: Any
    annotations: Optional[Tuple[Tuple[str, Any], ...]]
    globalns_id: int
    global_bindings: Tuple[Tuple[str, Any], ...]


@dataclass
class _FunctionValidationCacheEntry:
    """Identity-keyed cache entry for `validate_function_args`."""

    func_ref: "weakref.ref[Callable[..., Any]]"
    fingerprint: _SignatureFingerprint
    signature: inspect.Signature
    variadic_keyword_parameter: Optional[str]
    validators: Dict[Optional[_ConfigCacheKey], _ValidatedCallable]


_VALIDATE_FUNCTION_ARGS_LOCK = threading.RLock()
_VALIDATE_FUNCTION_ARGS_CACHE: Dict[int, _FunctionValidationCacheEntry] = {}


def _extract_annotation_names(annotation: Any) -> Optional[Tuple[str, ...]]:
    """Extract identifier names from a string or ForwardRef annotation.

    Args:
        annotation: Raw annotation object.

    Returns:
        Tuple of referenced identifier names, or None if parsing fails.
    """
    if isinstance(annotation, ForwardRef):
        expr = annotation.__forward_arg__
    elif isinstance(annotation, str):
        expr = annotation
    else:
        return ()

    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError:
        return None

    return tuple(
        dict.fromkeys(
            node.id for node in ast.walk(tree) if isinstance(node, ast.Name)
        )
    )


def _snapshot_annotations(
    target: Any,
) -> Optional[Tuple[Tuple[str, Any], ...]]:
    """Snapshot a callable's `__annotations__` dict as key/value pairs.

    Args:
        target: Callable object to inspect.

    Returns:
        Tuple of `(name, value)` pairs, or None when absent/non-mapping.
    """
    anns = getattr(target, "__annotations__", None)
    if isinstance(anns, Mapping):
        return tuple(anns.items())
    return None


def _capture_signature_fingerprint(
    func: Callable[..., Any],
) -> Optional[_SignatureFingerprint]:
    """Capture a lightweight fingerprint to detect annotation/alias changes.

    Args:
        func: Callable whose signature state should be snapshotted.

    Returns:
        A `_SignatureFingerprint`, or None if caching should be skipped.
    """
    unwrapped = inspect.unwrap(func)
    func_signature = getattr(func, "__signature__", _MISSING)
    func_wrapped = getattr(func, "__wrapped__", _MISSING)
    unwrapped_signature = getattr(unwrapped, "__signature__", _MISSING)
    annotations = _snapshot_annotations(unwrapped)
    globalns = getattr(unwrapped, "__globals__", None)
    globalns_id = id(globalns) if isinstance(globalns, Mapping) else 0

    raw_anns_to_scan: list[Any] = []
    if annotations is not None:
        raw_anns_to_scan.extend(value for _, value in annotations)
    if isinstance(func_signature, inspect.Signature):
        raw_anns_to_scan.extend(
            param.annotation for param in func_signature.parameters.values()
        )
        raw_anns_to_scan.append(func_signature.return_annotation)

    names: dict[str, None] = {}
    for ann in raw_anns_to_scan:
        extracted = _extract_annotation_names(ann)
        if extracted is None:
            return None
        for name in extracted:
            names[name] = None

    bindings: list[Tuple[str, Any]] = []
    if names and isinstance(globalns, Mapping):
        for name in names:
            val = globalns.get(name, _MISSING)
            if isinstance(val, (str, ForwardRef)):
                return None
            if val is func or val is unwrapped:
                return None
            bindings.append((name, val))

    return _SignatureFingerprint(
        func_signature=func_signature,
        func_wrapped=func_wrapped,
        unwrapped_signature=unwrapped_signature,
        annotations=annotations,
        globalns_id=globalns_id,
        global_bindings=tuple(bindings),
    )


def _fingerprint_matches(
    func: Callable[..., Any],
    fingerprint: _SignatureFingerprint,
) -> bool:
    """Return True if `func` still matches a cached `_SignatureFingerprint`.

    Args:
        func: Callable being validated.
        fingerprint: Previously captured fingerprint.

    Returns:
        Whether annotations, wrapper/signature attributes, and referenced
        global bindings are all unchanged by identity.
    """
    if getattr(func, "__signature__", _MISSING) is not (
        fingerprint.func_signature
    ):
        return False
    if getattr(func, "__wrapped__", _MISSING) is not fingerprint.func_wrapped:
        return False

    unwrapped = inspect.unwrap(func)
    if getattr(unwrapped, "__signature__", _MISSING) is not (
        fingerprint.unwrapped_signature
    ):
        return False

    anns = getattr(unwrapped, "__annotations__", None)
    if fingerprint.annotations is None:
        if isinstance(anns, Mapping):
            return False
    else:
        if not isinstance(anns, Mapping) or len(anns) != len(
            fingerprint.annotations
        ):
            return False
        for key, expected in fingerprint.annotations:
            if anns.get(key, _MISSING) is not expected:
                return False

    globalns = getattr(unwrapped, "__globals__", None)
    current_globalns_id = (
        id(globalns) if isinstance(globalns, Mapping) else 0
    )
    if current_globalns_id != fingerprint.globalns_id:
        return False

    if fingerprint.global_bindings:
        if not isinstance(globalns, Mapping):
            return False
        for name, expected in fingerprint.global_bindings:
            if globalns.get(name, _MISSING) is not expected:
                return False

    return True


def _evict_cache_entry(
    func_id: int, dead_ref: "weakref.ref[Callable[..., Any]]"
) -> None:
    """Remove a collected callable's entry without evicting reused ids."""
    with _VALIDATE_FUNCTION_ARGS_LOCK:
        entry = _VALIDATE_FUNCTION_ARGS_CACHE.get(func_id)
        if entry is not None and entry.func_ref is dead_ref:
            _VALIDATE_FUNCTION_ARGS_CACHE.pop(func_id, None)


def _make_config_cache_key(
    config: Optional[ConfigDict],
) -> Optional[_ConfigCacheKey]:
    """Build a hashable cache key for an optional Pydantic ConfigDict.

    Args:
        config: Optional Pydantic configuration dictionary.

    Returns:
        A sorted tuple of `(key, value_type, value)` entries if hashable,
        otherwise None.
    """
    if not config:
        return ()
    try:
        key = tuple(
            (k, type(v), v)
            for k, v in sorted(config.items(), key=lambda item: item[0])
        )
        hash(key)
        return key
    except TypeError:
        return None


def _build_validated_callable(
    signature: inspect.Signature,
    config: Optional[ConfigDict],
) -> Callable[..., Tuple[Tuple[Any, ...], Dict[str, Any]]]:
    """Compile a stateless Pydantic validate_call wrapper for a signature.

    Args:
        signature: Resolved function signature.
        config: Optional Pydantic configuration dictionary.

    Returns:
        A callable that validates arguments and returns `(args, kwargs)`.
    """

    def _capture(
        *args: Any, **kwargs: Any
    ) -> Tuple[Tuple[Any, ...], Dict[str, Any]]:
        return args, kwargs

    # Rebuild annotations from the resolved signature so Pydantic uses resolved
    # types rather than PEP 563 / `from __future__ import annotations` strings.
    _capture.__signature__ = signature  # type: ignore[attr-defined]
    _capture.__annotations__ = {
        name: parameter.annotation
        for name, parameter in signature.parameters.items()
        if parameter.annotation is not inspect.Parameter.empty
    }
    if signature.return_annotation is not inspect.Signature.empty:
        _capture.__annotations__["return"] = signature.return_annotation

    return cast(
        Callable[..., Tuple[Tuple[Any, ...], Dict[str, Any]]],
        validate_call(config=config, validate_return=False)(_capture),
    )


def validate_function_args(
    __func: Callable[..., Any],
    __config: Optional[ConfigDict],
    *args: Any,
    **kwargs: Any,
) -> Dict[str, Any]:
    """Validates arguments passed to a function.

    This function validates that all arguments to call the function exist and
    that the types match.

    It raises a pydantic.ValidationError if the validation fails.

    Args:
        __func: The function for which the arguments are passed.
        __config: The pydantic config for the underlying model that is created
            to validate the types of the arguments.
        *args: Function arguments.
        **kwargs: Function keyword arguments.

    Returns:
        The validated arguments.
    """
    from zenml.steps.utils import resolve_function_signature

    func_id = id(__func)
    config_key = _make_config_cache_key(__config)
    signature: Optional[inspect.Signature] = None
    variadic_keyword_parameter: Optional[str] = None
    validated_function: Optional[_ValidatedCallable] = None
    fingerprint: Optional[_SignatureFingerprint] = None
    can_cache_signature = False

    with _VALIDATE_FUNCTION_ARGS_LOCK:
        cached_entry = _VALIDATE_FUNCTION_ARGS_CACHE.get(func_id)
        if cached_entry is not None and cached_entry.func_ref() is __func:
            if _fingerprint_matches(__func, cached_entry.fingerprint):
                signature = cached_entry.signature
                variadic_keyword_parameter = (
                    cached_entry.variadic_keyword_parameter
                )
                fingerprint = cached_entry.fingerprint
                can_cache_signature = True
                if config_key is not None:
                    validated_function = cached_entry.validators.get(
                        config_key
                    )

    if signature is None:
        fingerprint = _capture_signature_fingerprint(__func)
        resolved = resolve_function_signature(__func)
        signature = resolved.signature
        can_cache_signature = (
            fingerprint is not None
            and not resolved.has_unresolved_param_annotations
        )
        variadic_keyword_parameter = next(
            (
                parameter.name
                for parameter in signature.parameters.values()
                if parameter.kind is inspect.Parameter.VAR_KEYWORD
            ),
            None,
        )

    if validated_function is None:
        validated_function = _build_validated_callable(signature, __config)
        if can_cache_signature and fingerprint is not None:
            func_ref: Optional[weakref.ref[Callable[..., Any]]] = None
            try:
                func_ref = weakref.ref(
                    __func,
                    lambda dead_ref, target_id=func_id: _evict_cache_entry(
                        target_id, dead_ref
                    ),
                )
            except TypeError:
                pass

            if func_ref is not None:
                with _VALIDATE_FUNCTION_ARGS_LOCK:
                    existing = _VALIDATE_FUNCTION_ARGS_CACHE.get(func_id)
                    if (
                        existing is not None
                        and existing.func_ref() is __func
                        and _fingerprint_matches(__func, existing.fingerprint)
                    ):
                        if config_key is not None and (
                            config_key in existing.validators
                            or len(existing.validators)
                            < _MAX_CONFIGS_PER_FUNC
                        ):
                            existing.validators.setdefault(
                                config_key, validated_function
                            )
                    else:
                        new_validators: Dict[
                            Optional[_ConfigCacheKey], _ValidatedCallable
                        ] = {}
                        if config_key is not None:
                            new_validators[config_key] = validated_function
                        _VALIDATE_FUNCTION_ARGS_CACHE[func_id] = (
                            _FunctionValidationCacheEntry(
                                func_ref=func_ref,
                                fingerprint=fingerprint,
                                signature=signature,
                                variadic_keyword_parameter=(
                                    variadic_keyword_parameter
                                ),
                                validators=new_validators,
                            )
                        )

    # This raises a pydantic.ValidationError in case the arguments are not valid
    validated_args, validated_kwargs = validated_function(*args, **kwargs)

    bound_arguments = dict(
        signature.bind(*validated_args, **validated_kwargs).arguments
    )

    if variadic_keyword_parameter and isinstance(
        bound_arguments.get(variadic_keyword_parameter), dict
    ):
        # If the function defines a variadic keyword parameter, we expand them
        # and include them flat in the return dictionary.
        variadic_keyword_arguments = bound_arguments.pop(
            variadic_keyword_parameter
        )
        bound_arguments.update(variadic_keyword_arguments)

    return bound_arguments


def model_validator_data_handler(
    raw_data: Any,
    base_class: Type[BaseModel],
    validation_info: ValidationInfo,
) -> Dict[str, Any]:
    """Utility function to parse raw input data of varying types to a dict.

    With the change to pydantic v2, validators which operate with "before"
    (or previously known as the "pre" parameter) are getting "Any" types of raw
    input instead of a "Dict[str, Any]" as before. Depending on the use-case,
    this can create conflicts after the migration and this function will be
    used as a helper function to handle different types of raw input data.

    A code snippet to showcase how the behavior changes. The "before" validator
    prints the type of the input:

        class Base(BaseModel):
            a: int = 3

        class MyClass(Base):
            @model_validator(mode="before")
            @classmethod
            def before_validator(cls, data: Any) -> Any:
                print(type(data))
                return {}

        one = MyClass() # prints "<class 'dict'>"
        MyClass.model_validate(one)  # prints NOTHING, it is already validated
        MyClass.model_validate("asdf")  # prints "<class 'str'>", fails without the modified return.
        MyClass.model_validate(RandomClass())  # prints "<class 'RandomClass'>", fails without the modified return.
        MyClass.model_validate(Base())  # prints "<class 'Base'>", fails without the modified return.
        MyClass.model_validate_json(json.dumps("aria"))  # prints "<class 'str'>", fails without the modified return.
        MyClass.model_validate_json(json.dumps([1]))  # prints "<class 'list'>", fails without the modified return.
        MyClass.model_validate_json(one.model_dump_json())  # prints "<class 'dict'>"

    Args:
        raw_data: The raw data passed to the validator, can be "Any" type.
        base_class: The class that the validator belongs to
        validation_info: Extra information about the validation process.

    Raises:
        TypeError: if the type of the data is not processable.
        ValueError: in case of an unknown validation mode.

    Returns:
        A dictionary which will be passed to the eventual validator of pydantic.
    """
    if validation_info.mode == "python":
        # This is mode is only active if people validate objects using pythonic
        # raw data such as MyClass(...) or MyClass.model_validate()

        if isinstance(raw_data, dict):
            # In most cases, this is the behavior as the raw input is a dict
            return raw_data

        elif isinstance(raw_data, base_class):
            # In some cases, we pass the same object type to the validation
            # in such cases, it is critical we keep the original structure of
            # fields that are already set.
            return dict(raw_data)

        elif issubclass(base_class, raw_data.__class__):
            # There are a few occurrences where the annotation of the field is
            # denoted by a subclass, and we use the instance of its super class
            # as the raw input. In such cases we will use the same approach as
            # before, while raising a debug message.
            logger.debug(
                f"During the validation of a `{base_class}` object, an instance"
                f"of `{raw_data.__class__}` (super class of `{base_class}`) "
                f"has been passed as raw input. This might lead to unexpected "
                f"behavior in case `{base_class}` have features which can not"
                f"be extracted from an instance of a `{raw_data.__class__}`."
            )
            return dict(raw_data)

        elif isinstance(raw_data, str):
            # If the raw input is a raw string, we can try to use the `json`
            # module to parse it. The resulting data needs to be a proper
            # dict for us to pass it to the validation process.
            try:
                json_data = json.loads(raw_data)

                if isinstance(json_data, dict):
                    return json_data
                else:
                    raise TypeError("The resulting json data is not a dict!")

            except (TypeError, JSONDecodeError) as e:
                raise TypeError(
                    "The raw json input string can not be converted to a "
                    f"dict: {e}"
                )
        else:
            raise TypeError(
                "Unsupported type of raw input data for the `python` validation"
                "mode of the pydantic class. Please consider changing the way "
                f"you are creating using the `{base_class}` or instead use"
                f"`{base_class}.model_validate_json()`."
            )

    elif validation_info.mode == "json":
        # This is mode is only active if people validate objects using json
        # input data such as MyClass.model_validate_json()
        if isinstance(raw_data, dict):
            return raw_data
        else:
            raise TypeError(
                f"The resulting JSON data {raw_data} is not a dict, therefore"
                f"can not be used by the validation process."
            )
    else:
        # Unknown validation mode
        raise ValueError(f"Unknown validation mode. {validation_info.mode}")


def before_validator_handler(
    method: Callable[..., Any],
) -> Callable[[Any, Any, Any], Any]:
    """Decorator to handle the raw input data for pydantic model validators.

    Args:
        method: the class method with the actual validation logic.

    Returns:
        the validator method
    """

    def before_validator(
        cls: Type[BaseModel], data: Any, validation_info: ValidationInfo
    ) -> Any:
        """Wrapper method to handle the raw data.

        Args:
            cls: the class handler
            data: the raw input data
            validation_info: the context of the validation.

        Returns:
            the validated data
        """
        data = model_validator_data_handler(
            raw_data=data, base_class=cls, validation_info=validation_info
        )
        return method(cls=cls, data=data)

    return before_validator


def has_validators(
    pydantic_class: Type[BaseModel],
    field_name: Optional[str] = None,
) -> bool:
    """Function to check if a Pydantic model or a pydantic field has validators.

    Args:
        pydantic_class: The class defining the pydantic model.
        field_name: Optional, field info. If specified, this function will focus
            on a singular field within the class. If not specified, it will
            check model validators.

    Returns:
        Whether the specified field or class has a validator or not.
    """
    # If field is not specified check model validators
    if field_name is None:
        if pydantic_class.__pydantic_decorators__.model_validators:
            return True

    # Else, check field validators
    else:
        # 1. Field validators can be defined through @field_validator decorators
        f_validators = pydantic_class.__pydantic_decorators__.field_validators

        for name, f_v in f_validators.items():
            if field_name in f_v.info.fields:
                return True

        # 2. Field validators can be defined through the Annotation[.....]
        field_info = pydantic_class.model_fields[field_name]
        if metadata := field_info.metadata:
            if any(
                isinstance(
                    m,
                    (
                        AfterValidator,
                        BeforeValidator,
                        PlainValidator,
                        WrapValidator,
                    ),
                )
                for m in metadata
            ):
                return True

    return False
