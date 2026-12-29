"""save and load objects to and from json or compatible formats in a recoverable way

`d = dataclasses.asdict(my_obj)` will give you a dict, but if some fields are not json-serializable,
you will get an error when you call `json.dumps(d)`. This module provides a way around that.

Instead, you define your class:

```python
@serializable_dataclass
class MyClass(SerializableDataclass):
    a: int
    b: str
```

and then you can call `my_obj.serialize()` to get a dict that can be serialized to json. So, you can do:

    >>> my_obj = MyClass(a=1, b="q")
    >>> s = json.dumps(my_obj.serialize())
    >>> s
    '{_FORMAT_KEY: "MyClass(SerializableDataclass)", "a": 1, "b": "q"}'
    >>> read_obj = MyClass.load(json.loads(s))
    >>> read_obj == my_obj
    True

This isn't too impressive on its own, but it gets more useful when you have nested classses,
or fields that are not json-serializable by default:

```python
@serializable_dataclass
class NestedClass(SerializableDataclass):
    x: str
    y: MyClass
    act_fun: torch.nn.Module = serializable_field(
        default=torch.nn.ReLU(),
        serialization_fn=lambda x: str(x),
        deserialize_fn=lambda x: getattr(torch.nn, x)(),
    )
```

which gives us:

    >>> nc = NestedClass(x="q", y=MyClass(a=1, b="q"), act_fun=torch.nn.Sigmoid())
    >>> s = json.dumps(nc.serialize())
    >>> s
    '{_FORMAT_KEY: "NestedClass(SerializableDataclass)", "x": "q", "y": {_FORMAT_KEY: "MyClass(SerializableDataclass)", "a": 1, "b": "q"}, "act_fun": "Sigmoid"}'
    >>> read_nc = NestedClass.load(json.loads(s))
    >>> read_nc == nc
    True

"""

from __future__ import annotations

import abc
import collections.abc
import dataclasses
import functools
import json
import re
import sys
import types
import typing
import warnings
from typing import Any, Optional, Type, TypeVar, overload, TYPE_CHECKING

from muutils.errormode import ErrorMode
from muutils.validate_type import validate_type
from muutils.json_serialize.serializable_field import (
    SerializableField,
    serializable_field,
)
from muutils.json_serialize.types import _FORMAT_KEY
from muutils.json_serialize.util import (
    JSONdict,
    array_safe_eq,
    dc_eq,
)

# pylint: disable=bad-mcs-classmethod-argument, too-many-arguments, protected-access

# For type checkers: always use typing_extensions which they can resolve
# At runtime: use stdlib if available (3.11+), else typing_extensions, else mock
if TYPE_CHECKING:
    from typing_extensions import dataclass_transform, Self
else:
    if sys.version_info >= (3, 11):
        from typing import dataclass_transform, Self
    else:
        try:
            from typing_extensions import dataclass_transform, Self
        except Exception:
            from muutils.json_serialize.dataclass_transform_mock import (
                dataclass_transform,
            )

            Self = TypeVar("Self")

T_SerializeableDataclass = TypeVar(
    "T_SerializeableDataclass", bound="SerializableDataclass"
)


class CantGetTypeHintsWarning(UserWarning):
    "special warning for when we can't get type hints"

    pass


class ZanjMissingWarning(UserWarning):
    "special warning for when [`ZANJ`](https://github.com/mivanit/ZANJ) is missing -- `register_loader_serializable_dataclass` will not work"

    pass


_zanj_loading_needs_import: bool = True
"flag to keep track of if we have successfully imported ZANJ"


def zanj_register_loader_serializable_dataclass(
    cls: typing.Type[T_SerializeableDataclass],
):
    """Register a serializable dataclass with the ZANJ import

    this allows `ZANJ().read()` to load the class and not just return plain dicts


    # TODO: there is some duplication here with register_loader_handler
    """
    global _zanj_loading_needs_import

    if _zanj_loading_needs_import:
        try:
            from zanj.loading import (  # type: ignore[import]  # pyright: ignore[reportMissingImports]
                LoaderHandler,  # pyright: ignore[reportUnknownVariableType]
                register_loader_handler,  # pyright: ignore[reportUnknownVariableType]
            )
        except ImportError:
            # NOTE: if ZANJ is not installed, then failing to register the loader handler doesnt matter
            # warnings.warn(
            #     "ZANJ not installed, cannot register serializable dataclass loader. ZANJ can be found at https://github.com/mivanit/ZANJ or installed via `pip install zanj`",
            #     ZanjMissingWarning,
            # )
            return

    _format: str = f"{cls.__name__}(SerializableDataclass)"
    lh: LoaderHandler = LoaderHandler(  # pyright: ignore[reportPossiblyUnboundVariable]
        check=lambda json_item, path=None, z=None: (  # type: ignore
            isinstance(json_item, dict)
            and _FORMAT_KEY in json_item
            and json_item[_FORMAT_KEY].startswith(_format)
        ),
        load=lambda json_item, path=None, z=None: cls.load(json_item),  # type: ignore
        uid=_format,
        source_pckg=cls.__module__,
        desc=f"{_format} loader via muutils.json_serialize.serializable_dataclass",
    )

    register_loader_handler(lh)  # pyright: ignore[reportPossiblyUnboundVariable]

    return lh


_DEFAULT_ON_TYPECHECK_MISMATCH: ErrorMode = ErrorMode.WARN
_DEFAULT_ON_TYPECHECK_ERROR: ErrorMode = ErrorMode.EXCEPT


class FieldIsNotInitOrSerializeWarning(UserWarning):
    pass


def SerializableDataclass__validate_field_type(
    self: SerializableDataclass,
    field: SerializableField | str,
    on_typecheck_error: ErrorMode = _DEFAULT_ON_TYPECHECK_ERROR,
) -> bool:
    """given a dataclass, check the field matches the type hint

    this function is written to `SerializableDataclass.validate_field_type`

    # Parameters:
     - `self : SerializableDataclass`
       `SerializableDataclass` instance
     - `field : SerializableField | str`
        field to validate, will get from `self.__dataclass_fields__` if an `str`
     - `on_typecheck_error : ErrorMode`
        what to do if type checking throws an exception (except, warn, ignore). If `ignore` and an exception is thrown, the function will return `False`
       (defaults to `_DEFAULT_ON_TYPECHECK_ERROR`)

    # Returns:
     - `bool`
        if the field type is correct. `False` if the field type is incorrect or an exception is thrown and `on_typecheck_error` is `ignore`
    """
    on_typecheck_error = ErrorMode.from_any(on_typecheck_error)

    # get field
    _field: SerializableField
    if isinstance(field, str):
        _field = self.__dataclass_fields__[field]  # type: ignore[attr-defined]
    else:
        _field = field

    # do nothing case
    if not _field.assert_type:
        return True

    # if field is not `init` or not `serialize`, skip but warn
    # TODO: how to handle fields which are not `init` or `serialize`?
    if not _field.init or not _field.serialize:
        warnings.warn(
            f"Field '{_field.name}' on class {self.__class__} is not `init` or `serialize`, so will not be type checked",
            FieldIsNotInitOrSerializeWarning,
        )
        return True

    assert isinstance(_field, SerializableField), (
        f"Field '{_field.name = }' on class {self.__class__ = } is not a SerializableField, but a {type(_field) = }"
    )

    # get field type hints
    try:
        field_type_hint: Any = get_cls_type_hints(self.__class__)[_field.name]
    except KeyError as e:
        on_typecheck_error.process(
            (
                f"Cannot get type hints for {self.__class__.__name__}, field {_field.name = } and so cannot validate.\n"
                + f"{get_cls_type_hints(self.__class__) = }\n"
                + f"Python version is {sys.version_info = }. You can:\n"
                + f"  - disable `assert_type`. Currently: {_field.assert_type = }\n"
                + f"  - use hints like `typing.Dict` instead of `dict` in type hints (this is required on python 3.8.x). You had {_field.type = }\n"
                + "  - use python 3.9.x or higher\n"
                + "  - specify custom type validation function via `custom_typecheck_fn`\n"
            ),
            except_cls=TypeError,
            except_from=e,
        )
        return False

    # get the value
    value: Any = getattr(self, _field.name)

    # validate the type
    try:
        type_is_valid: bool
        # validate the type with the default type validator
        if _field.custom_typecheck_fn is None:
            type_is_valid = validate_type(value, field_type_hint)
        # validate the type with a custom type validator
        else:
            type_is_valid = _field.custom_typecheck_fn(field_type_hint)

        return type_is_valid

    except Exception as e:
        on_typecheck_error.process(
            "exception while validating type: "
            + f"{_field.name = }, {field_type_hint = }, {type(field_type_hint) = }, {value = }",
            except_cls=ValueError,
            except_from=e,
        )
        return False


def SerializableDataclass__validate_fields_types__dict(
    self: SerializableDataclass,
    on_typecheck_error: ErrorMode = _DEFAULT_ON_TYPECHECK_ERROR,
) -> dict[str, bool]:
    """validate the types of all the fields on a `SerializableDataclass`. calls `SerializableDataclass__validate_field_type` for each field

    returns a dict of field names to bools, where the bool is if the field type is valid
    """
    on_typecheck_error = ErrorMode.from_any(on_typecheck_error)

    # if except, bundle the exceptions
    results: dict[str, bool] = dict()
    exceptions: dict[str, Exception] = dict()

    # for each field in the class
    cls_fields: typing.Sequence[SerializableField] = dataclasses.fields(self)  # type: ignore[arg-type, assignment]
    for field in cls_fields:
        try:
            results[field.name] = self.validate_field_type(field, on_typecheck_error)
        except Exception as e:
            results[field.name] = False
            exceptions[field.name] = e

    # figure out what to do with the exceptions
    if len(exceptions) > 0:
        on_typecheck_error.process(
            f"Exceptions while validating types of fields on {self.__class__.__name__}: {[x.name for x in cls_fields]}"
            + "\n\t"
            + "\n\t".join([f"{k}:\t{v}" for k, v in exceptions.items()]),
            except_cls=ValueError,
            # HACK: ExceptionGroup not supported in py < 3.11, so get a random exception from the dict
            except_from=list(exceptions.values())[0],
        )

    return results


def SerializableDataclass__validate_fields_types(
    self: SerializableDataclass,
    on_typecheck_error: ErrorMode = _DEFAULT_ON_TYPECHECK_ERROR,
) -> bool:
    """validate the types of all the fields on a `SerializableDataclass`. calls `SerializableDataclass__validate_field_type` for each field"""
    return all(
        SerializableDataclass__validate_fields_types__dict(
            self, on_typecheck_error=on_typecheck_error
        ).values()
    )


@dataclass_transform(
    field_specifiers=(serializable_field, SerializableField),
)
class SerializableDataclass(abc.ABC):
    """Base class for serializable dataclasses

    only for linting and type checking, still need to call `serializable_dataclass` decorator

    # Usage:

    ```python
    @serializable_dataclass
    class MyClass(SerializableDataclass):
        a: int
        b: str
    ```

    and then you can call `my_obj.serialize()` to get a dict that can be serialized to json. So, you can do:

        >>> my_obj = MyClass(a=1, b="q")
        >>> s = json.dumps(my_obj.serialize())
        >>> s
        '{_FORMAT_KEY: "MyClass(SerializableDataclass)", "a": 1, "b": "q"}'
        >>> read_obj = MyClass.load(json.loads(s))
        >>> read_obj == my_obj
        True

    This isn't too impressive on its own, but it gets more useful when you have nested classses,
    or fields that are not json-serializable by default:

    ```python
    @serializable_dataclass
    class NestedClass(SerializableDataclass):
        x: str
        y: MyClass
        act_fun: torch.nn.Module = serializable_field(
            default=torch.nn.ReLU(),
            serialization_fn=lambda x: str(x),
            deserialize_fn=lambda x: getattr(torch.nn, x)(),
        )
    ```

    which gives us:

        >>> nc = NestedClass(x="q", y=MyClass(a=1, b="q"), act_fun=torch.nn.Sigmoid())
        >>> s = json.dumps(nc.serialize())
        >>> s
        '{_FORMAT_KEY: "NestedClass(SerializableDataclass)", "x": "q", "y": {_FORMAT_KEY: "MyClass(SerializableDataclass)", "a": 1, "b": "q"}, "act_fun": "Sigmoid"}'
        >>> read_nc = NestedClass.load(json.loads(s))
        >>> read_nc == nc
        True
    """

    def serialize(self) -> dict[str, Any]:
        "returns the class as a dict, implemented by using `@serializable_dataclass` decorator"
        raise NotImplementedError(
            f"decorate {self.__class__ = } with `@serializable_dataclass`"
        )

    @overload
    @classmethod
    def load(cls, data: dict[str, Any]) -> Self: ...

    @overload
    @classmethod
    def load(cls, data: Self) -> Self: ...

    @classmethod
    def load(cls, data: dict[str, Any] | Self) -> Self:
        "takes in an appropriately structured dict and returns an instance of the class, implemented by using `@serializable_dataclass` decorator"
        raise NotImplementedError(f"decorate {cls = } with `@serializable_dataclass`")

    def validate_fields_types(
        self, on_typecheck_error: ErrorMode = _DEFAULT_ON_TYPECHECK_ERROR
    ) -> bool:
        """validate the types of all the fields on a `SerializableDataclass`. calls `SerializableDataclass__validate_field_type` for each field"""
        return SerializableDataclass__validate_fields_types(
            self, on_typecheck_error=on_typecheck_error
        )

    def validate_field_type(
        self,
        field: "SerializableField|str",
        on_typecheck_error: ErrorMode = _DEFAULT_ON_TYPECHECK_ERROR,
    ) -> bool:
        """given a dataclass, check the field matches the type hint"""
        return SerializableDataclass__validate_field_type(
            self, field, on_typecheck_error=on_typecheck_error
        )

    def __eq__(self, other: Any) -> bool:
        return dc_eq(self, other)

    def __hash__(self) -> int:
        "hashes the json-serialized representation of the class"
        return hash(json.dumps(self.serialize()))

    def diff(
        self, other: "SerializableDataclass", of_serialized: bool = False
    ) -> dict[str, Any]:
        """get a rich and recursive diff between two instances of a serializable dataclass

        ```python
        >>> Myclass(a=1, b=2).diff(Myclass(a=1, b=3))
        {'b': {'self': 2, 'other': 3}}
        >>> NestedClass(x="q1", y=Myclass(a=1, b=2)).diff(NestedClass(x="q2", y=Myclass(a=1, b=3)))
        {'x': {'self': 'q1', 'other': 'q2'}, 'y': {'b': {'self': 2, 'other': 3}}}
        ```

        # Parameters:
         - `other : SerializableDataclass`
           other instance to compare against
         - `of_serialized : bool`
           if true, compare serialized data and not raw values
           (defaults to `False`)

        # Returns:
         - `dict[str, Any]`


        # Raises:
         - `ValueError` : if the instances are not of the same type
         - `ValueError` : if the instances are `dataclasses.dataclass` but not `SerializableDataclass`
        """
        # match types
        if type(self) is not type(other):
            raise ValueError(
                f"Instances must be of the same type, but got {type(self) = } and {type(other) = }"
            )

        # initialize the diff result
        diff_result: dict = {}

        # if they are the same, return the empty diff
        try:
            if self == other:
                return diff_result
        except Exception:
            pass

        # if we are working with serialized data, serialize the instances
        if of_serialized:
            ser_self: JSONdict = self.serialize()
            ser_other: JSONdict = other.serialize()

        # for each field in the class
        for field in dataclasses.fields(self):  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]
            # skip fields that are not for comparison
            if not field.compare:
                continue

            # get values
            field_name: str = field.name
            self_value = getattr(self, field_name)
            other_value = getattr(other, field_name)

            # if the values are both serializable dataclasses, recurse
            if isinstance(self_value, SerializableDataclass) and isinstance(
                other_value, SerializableDataclass
            ):
                nested_diff: dict = self_value.diff(
                    other_value, of_serialized=of_serialized
                )
                if nested_diff:
                    diff_result[field_name] = nested_diff
            # only support serializable dataclasses
            elif dataclasses.is_dataclass(self_value) and dataclasses.is_dataclass(
                other_value
            ):
                raise ValueError("Non-serializable dataclass is not supported")
            else:
                # get the values of either the serialized or the actual values
                if of_serialized:
                    self_value_s = ser_self[field_name]  # pyright: ignore[reportPossiblyUnboundVariable, reportUnknownVariableType]
                    other_value_s = ser_other[field_name]  # pyright: ignore[reportPossiblyUnboundVariable, reportUnknownVariableType]
                else:
                    self_value_s = self_value
                    other_value_s = other_value
                # compare the values
                if not array_safe_eq(self_value_s, other_value_s):
                    diff_result[field_name] = {"self": self_value, "other": other_value}

        # return the diff result
        return diff_result

    def update_from_nested_dict(self, nested_dict: dict[str, Any]):
        """update the instance from a nested dict, useful for configuration from command line args

        # Parameters:
            - `nested_dict : dict[str, Any]`
                nested dict to update the instance with
        """
        for field in dataclasses.fields(self):  # type: ignore[arg-type]
            field_name: str = field.name
            self_value = getattr(self, field_name)

            if field_name in nested_dict:
                if isinstance(self_value, SerializableDataclass):
                    self_value.update_from_nested_dict(nested_dict[field_name])
                else:
                    setattr(self, field_name, nested_dict[field_name])

    def __copy__(self) -> "SerializableDataclass":
        "deep copy by serializing and loading the instance to json"
        return self.__class__.load(json.loads(json.dumps(self.serialize())))

    def __deepcopy__(self, memo: dict) -> "SerializableDataclass":
        "deep copy by serializing and loading the instance to json"
        return self.__class__.load(json.loads(json.dumps(self.serialize())))


_IDENTIFIER_RE: typing.Pattern[str] = re.compile(r"\b[A-Za-z_]\w*\b")


def _get_cls_own_annotations(cls: type) -> dict[str, Any]:
    """Get annotations defined directly on `cls` (not inherited), across Python 3.8+."""
    if sys.version_info >= (3, 14):
        import annotationlib

        return annotationlib.get_annotations(
            cls, format=annotationlib.Format.FORWARDREF
        )
    return cls.__dict__.get("__annotations__", {})


def _capture_defining_localns(
    cls: type, own_annotations: dict[str, Any]
) -> dict[str, Any]:
    """Capture local-scope symbols referenced by string annotations at decoration time.

    Under PEP 563 (`from __future__ import annotations`), annotations are strings and
    `typing.get_type_hints(cls)` only sees module globals. Capturing only symbols whose
    names appear in `own_annotations` lets local-scope classes resolve their type hints
    without retaining unrelated local variables or stack frames.
    """
    localns: dict[str, Any] = {cls.__name__: cls}

    referenced_names: set[str] = set()
    for ann in own_annotations.values():
        ann_str: Optional[str] = None
        if isinstance(ann, str):
            ann_str = ann
        elif isinstance(ann, typing.ForwardRef):
            ann_str = ann.__forward_arg__
        if ann_str is not None:
            referenced_names.update(_IDENTIFIER_RE.findall(ann_str))

    if not referenced_names:
        return localns

    mod = sys.modules.get(cls.__module__)
    mod_dict = mod.__dict__ if mod is not None else None

    frame: Optional[types.FrameType] = None
    try:
        frame = sys._getframe(1)
        # Skip frames inside this module (wrap / serializable_dataclass)
        while frame is not None and frame.f_code.co_filename == __file__:
            frame = frame.f_back
        defining_filename: Optional[str] = (
            frame.f_code.co_filename if frame is not None else None
        )
        # Walk enclosing non-module frames in the defining file (nested funcs / class bodies / exec)
        while (
            frame is not None
            and frame.f_code.co_filename == defining_filename
            and (frame.f_locals is not frame.f_globals or frame.f_globals is not mod_dict)
        ):
            f_locals = frame.f_locals
            for name in referenced_names:
                if name not in localns and name in f_locals:
                    localns[name] = f_locals[name]
            frame = frame.f_back
    except (AttributeError, ValueError):
        pass
    finally:
        del frame

    return localns


def _collect_cls_localns(cls: type) -> dict[str, Any]:
    """Collect captured local namespaces across `cls`'s MRO."""
    localns: dict[str, Any] = {}
    for base in reversed(cls.__mro__):
        base_localns = getattr(base, "_sdc_localns", None)
        if isinstance(base_localns, dict):
            localns.update(base_localns)
        localns[base.__name__] = base
    return localns


def _is_kw_only_annotation(
    field_type: Any, cls: type, localns: dict[str, Any]
) -> bool:
    """Check whether `field_type` is the `dataclasses.KW_ONLY` sentinel (including PEP 563 strings)."""
    kw_only_sentinel = getattr(dataclasses, "KW_ONLY", None)
    if kw_only_sentinel is None:
        return False
    if field_type is kw_only_sentinel:
        return True
    if isinstance(field_type, str):
        stripped = field_type.strip()
        if stripped == "KW_ONLY" or stripped.endswith(".KW_ONLY"):
            mod = sys.modules.get(cls.__module__)
            ns: dict[str, Any] = mod.__dict__ if mod is not None else {}
            try:
                resolved = eval(stripped, ns, localns)
            except Exception:
                return False
            return resolved is kw_only_sentinel
    return False


def _resolve_cls_type_hints_per_field(
    cls: type, localns: dict[str, Any]
) -> dict[str, Any]:
    """Best-effort per-field annotation evaluation when `typing.get_type_hints` fails on some fields."""
    resolved: dict[str, Any] = {}
    for base in reversed(cls.__mro__):
        base_mod = sys.modules.get(base.__module__)
        base_globals: dict[str, Any] = (
            base_mod.__dict__ if base_mod is not None else {}
        )
        for field_name, ann in _get_cls_own_annotations(base).items():
            val: Any
            if isinstance(ann, str):
                try:
                    val = eval(ann, base_globals, localns)
                except (NameError, TypeError, AttributeError, SyntaxError):
                    continue
            elif isinstance(ann, typing.ForwardRef):
                try:
                    val = eval(ann.__forward_arg__, base_globals, localns)
                except (NameError, TypeError, AttributeError, SyntaxError):
                    continue
            else:
                val = ann
            if val is None:
                val = type(None)
            resolved[field_name] = val
    return resolved


def _serialize_nested(value: Any) -> Any:
    """Recursively serialize nested `SerializableDataclass` or `.serialize()` objects inside containers."""
    if isinstance(value, SerializableDataclass):
        return value.serialize()
    if (
        not isinstance(value, type)
        and hasattr(value, "serialize")
        and callable(value.serialize)
    ):
        return value.serialize()
    if isinstance(value, list):
        return [_serialize_nested(item) for item in value]
    if type(value) is tuple:
        return tuple(_serialize_nested(item) for item in value)
    if isinstance(value, dict):
        return {k: _serialize_nested(v) for k, v in value.items()}
    return value


def _load_value_for_type_hint(value: Any, type_hint: Any) -> Any:
    """Recursively deserialize `value` according to its resolved `type_hint`."""
    if type_hint is None or type_hint is Any:
        return value

    # Direct loadable class (e.g. SerializableDataclass subclass or custom class with `.load`)
    if hasattr(type_hint, "load") and callable(type_hint.load):
        if isinstance(type_hint, type) and isinstance(value, type_hint):
            return value
        if isinstance(value, dict):
            return type_hint.load(value)
        raise FieldLoadingError(
            f"Cannot load value into {type_hint}, expected {type(value) = } to be a dict\n{value = }"
        )

    origin: Any = typing.get_origin(type_hint)
    args: tuple[Any, ...] = typing.get_args(type_hint)

    # Handle Optional[T], Union[T1, T2, ...], and T1 | T2 (PEP 604)
    union_type = getattr(types, "UnionType", None)
    if (origin is typing.Union) or (
        union_type is not None and origin is union_type
    ):
        if value is None and type(None) in args:
            return None

        non_none_args = [arg for arg in args if arg is not type(None)]
        if len(non_none_args) == 1:
            return _load_value_for_type_hint(value, non_none_args[0])

        # Multiple union members: prefer format-key match for SerializableDataclass dicts
        if isinstance(value, dict):
            fmt = value.get(_FORMAT_KEY) or value.get("__write_format__")
            if isinstance(fmt, str):
                for arg in non_none_args:
                    if (
                        isinstance(arg, type)
                        and fmt == f"{arg.__name__}(SerializableDataclass)"
                    ):
                        return _load_value_for_type_hint(value, arg)
                for arg in non_none_args:
                    if isinstance(arg, type) and fmt.startswith(
                        f"{arg.__name__}(SerializableDataclass)"
                    ):
                        return _load_value_for_type_hint(value, arg)

        # Keep already-instantiated non-container values (e.g. int, str, pre-loaded dataclass)
        for arg in non_none_args:
            if (
                isinstance(arg, type)
                and arg not in (dict, list, tuple)
                and isinstance(value, arg)
            ):
                if arg is int and isinstance(value, bool) and bool in non_none_args:
                    continue
                return value

        # Try structurally compatible union members
        for arg in non_none_args:
            arg_origin = typing.get_origin(arg)
            if isinstance(value, dict):
                is_candidate = (
                    (hasattr(arg, "load") and callable(arg.load))
                    or arg is dict
                    or arg_origin in (dict, typing.Mapping, collections.abc.Mapping)
                )
            elif isinstance(value, (list, tuple)):
                is_candidate = arg in (list, tuple) or arg_origin in (
                    list,
                    tuple,
                    typing.Sequence,
                    collections.abc.Sequence,
                )
            else:
                is_candidate = False

            if not is_candidate:
                continue
            try:
                loaded = _load_value_for_type_hint(value, arg)
            except (
                FieldLoadingError,
                FieldTypeMismatchError,
                TypeError,
                ValueError,
                KeyError,
            ):
                continue
            try:
                if validate_type(loaded, arg):
                    return loaded
            except Exception:
                return loaded

        return value

    # Handle list[T] / typing.List[T] / Sequence[T]
    if origin in (list, typing.Sequence, collections.abc.Sequence):
        if isinstance(value, list) and len(args) == 1:
            return [_load_value_for_type_hint(item, args[0]) for item in value]
        return value

    # Handle dict[K, V] / typing.Dict[K, V] / Mapping[K, V]
    if origin in (dict, typing.Mapping, collections.abc.Mapping):
        if isinstance(value, dict) and len(args) == 2:
            key_type, val_type = args
            return {
                _load_value_for_type_hint(k, key_type): _load_value_for_type_hint(
                    v, val_type
                )
                for k, v in value.items()
            }
        return value

    # Handle tuple[T, ...] and tuple[T1, T2, ...]
    if origin is tuple:
        if isinstance(value, (list, tuple)):
            if len(args) == 0:
                return tuple(value)
            if len(args) == 2 and args[1] is Ellipsis:
                return tuple(
                    _load_value_for_type_hint(item, args[0]) for item in value
                )
            if len(args) == len(value):
                return tuple(
                    _load_value_for_type_hint(item, arg)
                    for item, arg in zip(value, args)
                )
            return tuple(value)
        return value

    return value


# cache this so we don't have to keep getting it
# TODO: are the types hashable? does this even make sense?
@functools.lru_cache(typed=True)
def get_cls_type_hints_cached(cls: Type[T_SerializeableDataclass]) -> dict[str, Any]:
    "cached typing.get_type_hints for a class"
    localns: dict[str, Any] = _collect_cls_localns(cls)
    return typing.get_type_hints(cls, localns=localns)


def get_cls_type_hints(cls: Type[T_SerializeableDataclass]) -> dict[str, Any]:
    "helper function to get type hints for a class"
    cls_type_hints: dict[str, Any]
    localns: dict[str, Any]
    try:
        try:
            cls_type_hints = get_cls_type_hints_cached(cls)  # type: ignore
            if len(cls_type_hints) == 0:
                localns = _collect_cls_localns(cls)
                cls_type_hints = typing.get_type_hints(cls, localns=localns)
        except (TypeError, NameError):
            localns = _collect_cls_localns(cls)
            cls_type_hints = _resolve_cls_type_hints_per_field(cls, localns)
            if len(cls_type_hints) == 0 and len(dataclasses.fields(cls)) > 0:  # type: ignore[arg-type]
                raise

        if len(cls_type_hints) == 0 and len(dataclasses.fields(cls)) > 0:  # type: ignore[arg-type]
            raise ValueError(f"empty type hints for {cls.__name__ = }")
    except (TypeError, NameError, ValueError) as e:
        raise TypeError(
            f"Cannot get type hints for {cls = }\n"
            + f"  Python version is {sys.version_info = } (use hints like `typing.Dict` instead of `dict` in type hints on python < 3.9)\n"
            + f"  {dataclasses.fields(cls) = }\n"  # type: ignore[arg-type]
            + f"  {e = }"
        ) from e

    return cls_type_hints


class KWOnlyError(NotImplementedError):
    "kw-only dataclasses are not supported in python <3.9"

    pass


class FieldError(ValueError):
    "base class for field errors"

    pass


class NotSerializableFieldException(FieldError):
    "field is not a `SerializableField`"

    pass


class FieldSerializationError(FieldError):
    "error while serializing a field"

    pass


class FieldLoadingError(FieldError):
    "error while loading a field"

    pass


class FieldTypeMismatchError(FieldError, TypeError):
    "error when a field type does not match the type hint"

    pass


@dataclass_transform(
    field_specifiers=(serializable_field, SerializableField),
)
def serializable_dataclass(
    # this should be `_cls: Type[T] | None = None,` but mypy doesn't like it
    _cls=None,  # type: ignore
    *,
    init: bool = True,
    repr: bool = True,  # this overrides the actual `repr` builtin, but we have to match the interface of `dataclasses.dataclass`
    eq: bool = True,
    order: bool = False,
    unsafe_hash: bool = False,
    frozen: bool = False,
    properties_to_serialize: Optional[list[str]] = None,
    register_handler: bool = True,
    on_typecheck_error: ErrorMode = _DEFAULT_ON_TYPECHECK_ERROR,
    on_typecheck_mismatch: ErrorMode = _DEFAULT_ON_TYPECHECK_MISMATCH,
    methods_no_override: list[str] | None = None,
    **kwargs: Any,
) -> Any:
    """decorator to make a dataclass serializable. **must also make it inherit from `SerializableDataclass`!!**

    types will be validated (like pydantic) unless `on_typecheck_mismatch` is set to `ErrorMode.IGNORE`

    behavior of most kwargs matches that of `dataclasses.dataclass`, but with some additional kwargs. any kwargs not listed here are passed to `dataclasses.dataclass`

    Returns the same class as was passed in, with dunder methods added based on the fields defined in the class.

    Examines PEP 526 `__annotations__` to determine fields.

    If init is true, an `__init__()` method is added to the class. If repr is true, a `__repr__()` method is added. If order is true, rich comparison dunder methods are added. If unsafe_hash is true, a `__hash__()` method function is added. If frozen is true, fields may not be assigned to after instance creation.

    ```python
    @serializable_dataclass(kw_only=True)
    class Myclass(SerializableDataclass):
        a: int
        b: str
    ```
    ```python
    >>> Myclass(a=1, b="q").serialize()
    {_FORMAT_KEY: 'Myclass(SerializableDataclass)', 'a': 1, 'b': 'q'}
    ```

    # Parameters:

    - `_cls : _type_`
       class to decorate. don't pass this arg, just use this as a decorator
       (defaults to `None`)
    - `init : bool`
       whether to add an `__init__` method
       *(passed to dataclasses.dataclass)*
       (defaults to `True`)
    - `repr : bool`
       whether to add a `__repr__` method
       *(passed to dataclasses.dataclass)*
       (defaults to `True`)
    - `order : bool`
       whether to add rich comparison methods
       *(passed to dataclasses.dataclass)*
       (defaults to `False`)
    - `unsafe_hash : bool`
       whether to add a `__hash__` method
       *(passed to dataclasses.dataclass)*
       (defaults to `False`)
    - `frozen : bool`
       whether to make the class frozen
       *(passed to dataclasses.dataclass)*
       (defaults to `False`)
    - `properties_to_serialize : Optional[list[str]]`
       which properties to add to the serialized data dict
       **SerializableDataclass only**
       (defaults to `None`)
    - `register_handler : bool`
        if true, register the class with ZANJ for loading
        **SerializableDataclass only**
        (defaults to `True`)
    - `on_typecheck_error : ErrorMode`
        what to do if type checking throws an exception (except, warn, ignore). If `ignore` and an exception is thrown, type validation will still return false
        **SerializableDataclass only**
    - `on_typecheck_mismatch : ErrorMode`
        what to do if a type mismatch is found (except, warn, ignore). If `ignore`, type validation will return `True`
        **SerializableDataclass only**
    - `methods_no_override : list[str]|None`
        list of methods that should not be overridden by the decorator
        by default, `__eq__`, `serialize`, `load`, and `validate_fields_types` are overridden by this function,
        but you can disable this if you'd rather write your own. `dataclasses.dataclass` might still overwrite these, and those options take precedence
        **SerializableDataclass only**
        (defaults to `None`)
    - `**kwargs`
        *(passed to dataclasses.dataclass)*

    # Returns:

    - `_type_`
       the decorated class

    # Raises:

    - `KWOnlyError` : only raised if `kw_only` is `True` and python version is <3.9, since `dataclasses.dataclass` does not support this
    - `NotSerializableFieldException` : if a field is not a `SerializableField`
    - `FieldSerializationError` : if there is an error serializing a field
    - `AttributeError` : if a property is not found on the class
    - `FieldLoadingError` : if there is an error loading a field
    """
    # -> Union[Callable[[Type[T]], Type[T]], Type[T]]:
    on_typecheck_error = ErrorMode.from_any(on_typecheck_error)
    on_typecheck_mismatch = ErrorMode.from_any(on_typecheck_mismatch)

    if properties_to_serialize is None:
        _properties_to_serialize: list = list()
    else:
        _properties_to_serialize = properties_to_serialize

    def wrap(cls: Type[T_SerializeableDataclass]) -> Type[T_SerializeableDataclass]:
        own_annotations: dict[str, Any] = _get_cls_own_annotations(cls)
        captured_localns: dict[str, Any] = _capture_defining_localns(
            cls, own_annotations
        )
        setattr(cls, "_sdc_localns", captured_localns)

        # Replace regular annotated fields with SerializableField while preserving plain defaults
        for field_name, field_type in own_annotations.items():
            if _is_kw_only_annotation(field_type, cls, captured_localns):
                continue
            field_value = getattr(cls, field_name, dataclasses.MISSING)
            if isinstance(field_value, types.MemberDescriptorType):
                field_value = dataclasses.MISSING
            if not isinstance(field_value, SerializableField):
                if isinstance(field_value, dataclasses.Field):
                    # Convert the field to a SerializableField while preserving properties
                    field_value = SerializableField.from_Field(field_value)
                else:
                    # Create a new SerializableField preserving any plain default value
                    field_value = serializable_field(default=field_value)
                setattr(cls, field_name, field_value)

        # special check, kw_only is not supported in python <3.9 and `dataclasses.MISSING` is truthy
        if sys.version_info < (3, 10):
            if "kw_only" in kwargs:
                if kwargs["kw_only"] == True:  # noqa: E712
                    raise KWOnlyError(
                        "kw_only is not supported in python < 3.10, but if you pass a `False` value, it will be ignored"
                    )
                else:
                    del kwargs["kw_only"]

        # call `dataclasses.dataclass` to set some stuff up
        cls = dataclasses.dataclass(  # type: ignore[call-overload]
            cls,
            init=init,
            repr=repr,
            eq=eq,
            order=order,
            unsafe_hash=unsafe_hash,
            frozen=frozen,
            **kwargs,
        )

        # copy these to the class
        cls._properties_to_serialize = _properties_to_serialize.copy()  # type: ignore[attr-defined]

        # ======================================================================
        # define `serialize` func
        # done locally since it depends on args to the decorator
        # ======================================================================
        def serialize(self: Any) -> dict[str, Any]:
            result: dict[str, Any] = {
                _FORMAT_KEY: f"{self.__class__.__name__}(SerializableDataclass)"
            }
            # for each field in the class
            for field in dataclasses.fields(self):  # type: ignore[arg-type]
                # need it to be our special SerializableField
                if not isinstance(field, SerializableField):
                    raise NotSerializableFieldException(
                        f"Field '{field.name}' on class {self.__class__.__module__}.{self.__class__.__name__} is not a `SerializableField`, "
                        f"but a {type(field)} "
                        "this state should be inaccessible, please report this bug!"
                    )

                # try to save it
                if field.serialize:
                    value: Any = None  # init before try in case getattr raises
                    try:
                        # get the val
                        value = getattr(self, field.name)
                        # if it is a serializable dataclass, serialize it
                        if isinstance(value, SerializableDataclass):
                            value = value.serialize()
                        # if the value has a serialization function, use that
                        elif (
                            not isinstance(value, type)
                            and hasattr(value, "serialize")
                            and callable(value.serialize)  # pyright: ignore[reportAttributeAccessIssue]
                        ):
                            value = value.serialize()  # pyright: ignore[reportAttributeAccessIssue]
                        # if the field has a serialization function, use that
                        # it would be nice to be able to override a class's `.serialize()`, but that could lead to some inconsistencies!
                        elif field.serialization_fn:
                            value = field.serialization_fn(value)
                        else:
                            # recursively serialize nested SerializableDataclass / `.serialize()` items in containers
                            value = _serialize_nested(value)

                        # store the value in the result
                        result[field.name] = value
                    except Exception as e:
                        raise FieldSerializationError(
                            "\n".join(
                                [
                                    f"Error serializing field '{field.name}' on class {self.__class__.__module__}.{self.__class__.__name__}",
                                    f"{field = }",
                                    f"{value or '<unavailable>' = }",
                                    f"{self = }",
                                ]
                            )
                        ) from e

            # store each property if we can get it
            for prop in self._properties_to_serialize:
                if hasattr(cls, prop):
                    value = getattr(self, prop)
                    result[prop] = value
                else:
                    raise AttributeError(
                        f"Cannot serialize property '{prop}' on class {self.__class__.__module__}.{self.__class__.__name__}"
                        + f"but it is in {self._properties_to_serialize = }"
                        + f"\n{self = }"
                    )

            return result

        # ======================================================================
        # define `load` func
        # done locally since it depends on args to the decorator
        # ======================================================================
        # mypy thinks this isnt a classmethod
        @classmethod  # type: ignore[misc]
        def load(
            cls: type[T_SerializeableDataclass],
            data: dict[str, Any] | T_SerializeableDataclass,
        ) -> T_SerializeableDataclass:
            # HACK: this is kind of ugly, but it fixes a lot of issues for when we do recursive loading with ZANJ
            if isinstance(data, cls):
                return data

            assert isinstance(data, typing.Mapping), (
                f"When loading {cls.__name__ = } expected a Mapping, but got {type(data) = }:\n{data = }"
            )

            cls_type_hints: dict[str, Any] = get_cls_type_hints(cls)

            # initialize dict for keeping what we will pass to the constructor
            ctor_kwargs: dict[str, Any] = dict()

            # iterate over the fields of the class
            # mypy doesn't recognize @dataclass_transform for dataclasses.fields()
            # https://github.com/python/mypy/issues/16241
            for field in dataclasses.fields(cls):  # type: ignore[arg-type]
                # check if the field is a SerializableField
                assert isinstance(field, SerializableField), (
                    f"Field '{field.name}' on class {cls.__name__} is not a SerializableField, but a {type(field)}. this state should be inaccessible, please report this bug!\nhttps://github.com/mivanit/muutils/issues/new"
                )

                # check if the field is in the data and if it should be initialized
                if (field.name in data) and field.init:
                    # get the value, we will be processing it
                    value: Any = data[field.name]

                    # get the type hint for the field
                    field_type_hint: Any = cls_type_hints.get(field.name, None)

                    # we rely on the init of `SerializableField` to check that only one of `loading_fn` and `deserialize_fn` is set
                    if field.deserialize_fn:
                        # if it has a deserialization function, use that
                        value = field.deserialize_fn(value)
                    elif field.loading_fn:
                        # if it has a loading function, use that
                        value = field.loading_fn(data)
                    else:
                        # recursively load direct or container-nested loadable types from type hints
                        value = _load_value_for_type_hint(value, field_type_hint)

                    # store the value in the constructor kwargs
                    ctor_kwargs[field.name] = value

            # create a new instance of the class with the constructor kwargs
            output: T_SerializeableDataclass = cls(**ctor_kwargs)

            # validate the types of the fields if needed
            if on_typecheck_mismatch != ErrorMode.IGNORE:
                fields_valid: dict[str, bool] = (
                    SerializableDataclass__validate_fields_types__dict(
                        output,
                        on_typecheck_error=on_typecheck_error,
                    )
                )

                # if there are any fields that are not valid, raise an error
                if not all(fields_valid.values()):
                    msg: str = (
                        f"Type mismatch in fields of {cls.__name__}:\n"
                        + "\n".join(
                            [
                                f"{k}:\texpected {cls_type_hints.get(k) = }, but got value {getattr(output, k) = }, {type(getattr(output, k)) = }"
                                for k, v in fields_valid.items()
                                if not v
                            ]
                        )
                    )

                    on_typecheck_mismatch.process(
                        msg, except_cls=FieldTypeMismatchError
                    )

            # return the new instance
            return output

        _methods_no_override: set[str]
        if methods_no_override is None:
            _methods_no_override = set()
        else:
            _methods_no_override = set(methods_no_override)

        if _methods_no_override - {
            "__eq__",
            "serialize",
            "load",
            "validate_fields_types",
        }:
            warnings.warn(
                f"Unknown methods in `methods_no_override`: {_methods_no_override = }"
            )

        # mypy says "Type cannot be declared in assignment to non-self attribute" so thats why I've left the hints in the comments
        if "serialize" not in _methods_no_override:
            # type is `Callable[[T], dict]`
            cls.serialize = serialize  # type: ignore[attr-defined, method-assign]
        if "load" not in _methods_no_override:
            # type is `Callable[[dict], T]`
            cls.load = load  # type: ignore[attr-defined, method-assign, assignment]

        if "validate_field_type" not in _methods_no_override:
            # type is `Callable[[T, ErrorMode], bool]`
            cls.validate_fields_types = SerializableDataclass__validate_fields_types  # type: ignore[attr-defined, method-assign]

        if "__eq__" not in _methods_no_override:
            # type is `Callable[[T, T], bool]`
            cls.__eq__ = lambda self, other: dc_eq(self, other)  # type: ignore[assignment]

        # Register the class with ZANJ
        if register_handler:
            zanj_register_loader_serializable_dataclass(cls)

        return cls

    if _cls is None:
        return wrap
    else:
        return wrap(_cls)
