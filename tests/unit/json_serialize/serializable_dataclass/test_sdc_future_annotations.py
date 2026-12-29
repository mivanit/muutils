from __future__ import annotations

import copy
import dataclasses
import json
import sys
from typing import ClassVar, Dict, List, Optional, Tuple, TYPE_CHECKING, Union

import pytest

from muutils.errormode import ErrorMode
from muutils.json_serialize import (
    SerializableDataclass,
    serializable_dataclass,
    serializable_field,
)
from muutils.json_serialize.serializable_dataclass import (
    FieldLoadingError,
    FieldTypeMismatchError,
)
from muutils.json_serialize.types import _FORMAT_KEY

if TYPE_CHECKING:

    class GhostType:
        pass


# ============================================================================
# Module-level classes (including forward references under PEP 563)
# ============================================================================


@serializable_dataclass(on_typecheck_mismatch=ErrorMode.EXCEPT)
class Inner(SerializableDataclass):
    value: int = 0


@serializable_dataclass(on_typecheck_mismatch=ErrorMode.EXCEPT)
class OuterContainers(SerializableDataclass):
    direct: Inner
    items: List[Inner] = serializable_field(default_factory=list)
    mapping: Dict[str, Inner] = serializable_field(default_factory=dict)
    optional_item: Optional[Inner] = None
    pair: Tuple[Inner, str] = serializable_field(
        default_factory=lambda: (Inner(value=0), "default")
    )


@serializable_dataclass(on_typecheck_mismatch=ErrorMode.EXCEPT)
class ForwardOuter(SerializableDataclass):
    item: ForwardInner
    items: List[ForwardInner] = serializable_field(default_factory=list)
    tag: str = "default"


@serializable_dataclass(on_typecheck_mismatch=ErrorMode.EXCEPT)
class ForwardInner(SerializableDataclass):
    x: int = 1


@serializable_dataclass(on_typecheck_mismatch=ErrorMode.EXCEPT)
class DeepNested(SerializableDataclass):
    grid: List[List[Inner]] = serializable_field(default_factory=list)
    by_key: Dict[str, List[Optional[Inner]]] = serializable_field(default_factory=dict)
    list_of_dicts: List[Dict[str, Inner]] = serializable_field(default_factory=list)


@serializable_dataclass(on_typecheck_mismatch=ErrorMode.EXCEPT)
class UnionA(SerializableDataclass):
    a: int = 1


@serializable_dataclass(on_typecheck_mismatch=ErrorMode.EXCEPT)
class UnionB(SerializableDataclass):
    b: str = "hello"


@serializable_dataclass(on_typecheck_mismatch=ErrorMode.EXCEPT)
class UnionSubA(UnionA):
    extra: float = 2.5


@serializable_dataclass(on_typecheck_mismatch=ErrorMode.EXCEPT)
class UnionHolder(SerializableDataclass):
    ab: Union[UnionA, UnionB]
    base_or_sub: Union[UnionA, UnionSubA]
    list_union: Union[List[int], List[UnionA]]
    opt_b: Optional[UnionB] = None


@serializable_dataclass(on_typecheck_mismatch=ErrorMode.EXCEPT)
class MixedPlainDefaults(SerializableDataclass):
    required: str
    sf_default: int = serializable_field(default=10)
    plain_int: int = 42
    plain_none: Optional[str] = None
    plain_false: bool = False
    plain_zero: int = 0
    plain_empty_str: str = ""
    sf_factory: List[Inner] = serializable_field(default_factory=list)
    plain_after_factory: str = "after"
    dc_field_default: int = dataclasses.field(default=99)
    plain_after_dc_field: float = 1.5


@serializable_dataclass(on_typecheck_mismatch=ErrorMode.EXCEPT)
class WithClassVar(SerializableDataclass):
    VERSION: ClassVar[int] = 3
    sf_val: int = serializable_field(default=1)
    plain_val: str = "ok"


@serializable_dataclass(on_typecheck_mismatch=ErrorMode.EXCEPT)
class WithTypeCheckingField(SerializableDataclass):
    items: List[Inner] = serializable_field(default_factory=list)
    ghost: Optional[GhostType] = serializable_field(default=None, assert_type=False)


# ============================================================================
# Tests for nested SerializableDataclass in containers under PEP 563
# ============================================================================


def test_nested_containers_roundtrip():
    outer = OuterContainers(
        direct=Inner(value=1),
        items=[Inner(value=2), Inner(value=3)],
        mapping={"a": Inner(value=4), "b": Inner(value=5)},
        optional_item=Inner(value=6),
        pair=(Inner(value=7), "seven"),
    )

    serialized = outer.serialize()
    assert serialized["items"] == [
        {"value": 2, _FORMAT_KEY: "Inner(SerializableDataclass)"},
        {"value": 3, _FORMAT_KEY: "Inner(SerializableDataclass)"},
    ]
    assert serialized["mapping"]["a"] == {
        "value": 4,
        _FORMAT_KEY: "Inner(SerializableDataclass)",
    }

    json_str = json.dumps(serialized)
    loaded = OuterContainers.load(json.loads(json_str))
    assert loaded == outer
    assert isinstance(loaded.direct, Inner)
    assert all(isinstance(item, Inner) for item in loaded.items)
    assert all(isinstance(val, Inner) for val in loaded.mapping.values())
    assert isinstance(loaded.optional_item, Inner)
    assert isinstance(loaded.pair, tuple)
    assert isinstance(loaded.pair[0], Inner)
    assert loaded.validate_fields_types() is True


def test_nested_optional_none_and_empty_containers():
    outer = OuterContainers(direct=Inner(value=10))
    assert outer.items == []
    assert outer.mapping == {}
    assert outer.optional_item is None

    loaded = OuterContainers.load(json.loads(json.dumps(outer.serialize())))
    assert loaded == outer
    assert loaded.optional_item is None
    assert loaded.items == []
    assert loaded.mapping == {}


def test_forward_reference_nested_containers():
    outer = ForwardOuter(
        item=ForwardInner(x=10),
        items=[ForwardInner(x=20), ForwardInner(x=30)],
    )
    assert outer.tag == "default"

    loaded = ForwardOuter.load(json.loads(json.dumps(outer.serialize())))
    assert loaded == outer
    assert isinstance(loaded.item, ForwardInner)
    assert [i.x for i in loaded.items] == [20, 30]


def test_deeply_nested_containers_and_deepcopy():
    deep = DeepNested(
        grid=[[Inner(value=1)], [Inner(value=2), Inner(value=3)]],
        by_key={"k1": [Inner(value=4), None], "k2": []},
        list_of_dicts=[{"x": Inner(value=5)}, {}],
    )

    loaded = DeepNested.load(json.loads(json.dumps(deep.serialize())))
    assert loaded == deep
    assert isinstance(loaded.grid[1][0], Inner)
    assert isinstance(loaded.by_key["k1"][0], Inner)
    assert loaded.by_key["k1"][1] is None
    assert isinstance(loaded.list_of_dicts[0]["x"], Inner)

    cloned = copy.deepcopy(deep)
    assert cloned == deep
    assert cloned is not deep


def test_union_disambiguation():
    holder1 = UnionHolder(
        ab=UnionB(b="world"),
        base_or_sub=UnionSubA(a=5, extra=3.5),
        list_union=[UnionA(a=9)],
        opt_b=UnionB(b="present"),
    )
    loaded1 = UnionHolder.load(json.loads(json.dumps(holder1.serialize())))
    assert loaded1 == holder1
    assert isinstance(loaded1.ab, UnionB)
    assert isinstance(loaded1.base_or_sub, UnionSubA)
    assert isinstance(loaded1.list_union[0], UnionA)
    assert isinstance(loaded1.opt_b, UnionB)

    holder2 = UnionHolder(
        ab=UnionA(a=2),
        base_or_sub=UnionA(a=3),
        list_union=[1, 2, 3],
        opt_b=None,
    )
    loaded2 = UnionHolder.load(json.loads(json.dumps(holder2.serialize())))
    assert loaded2 == holder2
    assert type(loaded2.ab) is UnionA
    assert type(loaded2.base_or_sub) is UnionA
    assert loaded2.list_union == [1, 2, 3]
    assert loaded2.opt_b is None


def test_preloaded_instances_in_containers():
    """ZANJ bottom-up loading may pass already-instantiated inner objects to load()."""
    loaded = OuterContainers.load(
        {
            "direct": Inner(value=1),
            "items": [Inner(value=2), Inner(value=3)],
            "mapping": {"k": Inner(value=4)},
            "optional_item": Inner(value=5),
        }
    )
    assert loaded.direct == Inner(value=1)
    assert loaded.items == [Inner(value=2), Inner(value=3)]
    assert loaded.mapping == {"k": Inner(value=4)}
    assert loaded.optional_item == Inner(value=5)


def test_type_checking_only_field_fallback():
    obj = WithTypeCheckingField(items=[Inner(value=42)])
    loaded = WithTypeCheckingField.load(json.loads(json.dumps(obj.serialize())))
    assert loaded == obj
    assert isinstance(loaded.items[0], Inner)
    assert loaded.ghost is None


def test_local_scope_nested_and_self_referential():
    @serializable_dataclass(on_typecheck_mismatch=ErrorMode.EXCEPT)
    class LocalInner(SerializableDataclass):
        value: int = 0

    @serializable_dataclass(on_typecheck_mismatch=ErrorMode.EXCEPT)
    class LocalOuter(SerializableDataclass):
        items: List[LocalInner] = serializable_field(default_factory=list)
        mapping: Dict[str, LocalInner] = serializable_field(default_factory=dict)
        opt: Optional[LocalInner] = None
        plain_after: int = 7

    outer = LocalOuter(
        items=[LocalInner(value=1)],
        mapping={"a": LocalInner(value=2)},
        opt=LocalInner(value=3),
    )
    assert outer.plain_after == 7
    loaded = LocalOuter.load(json.loads(json.dumps(outer.serialize())))
    assert loaded == outer
    assert isinstance(loaded.items[0], LocalInner)
    assert isinstance(loaded.mapping["a"], LocalInner)
    assert isinstance(loaded.opt, LocalInner)

    @serializable_dataclass(on_typecheck_mismatch=ErrorMode.EXCEPT)
    class LocalNode(SerializableDataclass):
        name: str
        child: Optional[LocalNode] = None
        children: List[LocalNode] = serializable_field(default_factory=list)

    tree = LocalNode(
        name="root",
        child=LocalNode(name="left"),
        children=[LocalNode(name="c1"), LocalNode(name="c2")],
    )
    loaded_tree = LocalNode.load(json.loads(json.dumps(tree.serialize())))
    assert loaded_tree == tree
    assert isinstance(loaded_tree.child, LocalNode)
    assert all(isinstance(c, LocalNode) for c in loaded_tree.children)


def test_local_scope_class_works_after_factory_returns():
    def make_classes():
        @serializable_dataclass(on_typecheck_mismatch=ErrorMode.EXCEPT)
        class FactoryInner(SerializableDataclass):
            n: int = 5

        @serializable_dataclass(on_typecheck_mismatch=ErrorMode.EXCEPT)
        class FactoryOuter(SerializableDataclass):
            items: List[FactoryInner] = serializable_field(default_factory=list)

        return FactoryOuter, FactoryInner

    OuterCls, InnerCls = make_classes()
    inst = OuterCls(items=[InnerCls(n=12)])
    loaded = OuterCls.load(json.loads(json.dumps(inst.serialize())))
    assert loaded == inst
    assert isinstance(loaded.items[0], InnerCls)


# ============================================================================
# Tests for plain `= value` defaults mixed with `serializable_field`
# ============================================================================


def test_plain_defaults_after_serializable_field():
    obj = MixedPlainDefaults(required="req")
    assert obj.required == "req"
    assert obj.sf_default == 10
    assert obj.plain_int == 42
    assert obj.plain_none is None
    assert obj.plain_false is False
    assert obj.plain_zero == 0
    assert obj.plain_empty_str == ""
    assert obj.sf_factory == []
    assert obj.plain_after_factory == "after"
    assert obj.dc_field_default == 99
    assert obj.plain_after_dc_field == 1.5

    loaded = MixedPlainDefaults.load(json.loads(json.dumps(obj.serialize())))
    assert loaded == obj


def test_classvar_and_plain_defaults():
    obj = WithClassVar()
    assert obj.VERSION == 3
    assert obj.sf_val == 1
    assert obj.plain_val == "ok"

    serialized = obj.serialize()
    assert "VERSION" not in serialized
    loaded = WithClassVar.load(json.loads(json.dumps(serialized)))
    assert loaded == obj


def test_invalid_field_order_and_mutable_default_still_raise():
    with pytest.raises(TypeError):

        @serializable_dataclass
        class BadOrder(SerializableDataclass):
            a: int = 1
            b: int  # type: ignore

    with pytest.raises(ValueError):

        @serializable_dataclass
        class BadMutable(SerializableDataclass):
            items: List[int] = []  # type: ignore


def test_container_error_handling():
    with pytest.raises(FieldLoadingError):
        OuterContainers.load({"direct": {"value": 1}, "items": [123]})

    with pytest.raises(FieldTypeMismatchError):
        OuterContainers.load({"direct": {"value": 1}, "items": "not_a_list"})


# ============================================================================
# Version-gated tests for PEP 585 (3.9+) and PEP 604 / KW_ONLY (3.10+)
# ============================================================================


@pytest.mark.skipif(
    sys.version_info < (3, 9), reason="PEP 585 builtin generics require Python 3.9+"
)
def test_issue_66_exact_reproducer_pep585():
    if sys.version_info >= (3, 9):

        @serializable_dataclass(on_typecheck_mismatch=ErrorMode.EXCEPT)
        class RepInner(SerializableDataclass):
            value: int = 0

        @serializable_dataclass(on_typecheck_mismatch=ErrorMode.EXCEPT)
        class RepOuter(SerializableDataclass):
            items: list[RepInner] = serializable_field(default_factory=list)
            mapping: dict[str, RepInner] = serializable_field(default_factory=dict)
            plain_after: int = 42

        outer = RepOuter(
            items=[RepInner(value=42)], mapping={"k": RepInner(value=7)}
        )
        assert outer.plain_after == 42

        data = outer.serialize()
        json_str = json.dumps(data)
        loaded = RepOuter.load(json.loads(json_str))
        assert loaded == outer
        assert isinstance(loaded.items[0], RepInner)
        assert isinstance(loaded.mapping["k"], RepInner)


@pytest.mark.skipif(
    sys.version_info < (3, 10),
    reason="PEP 604 union syntax and dataclasses.KW_ONLY require Python 3.10+",
)
def test_pep604_union_and_kw_only_sentinel():
    if sys.version_info >= (3, 10):

        @serializable_dataclass(on_typecheck_mismatch=ErrorMode.EXCEPT)
        class Leaf(SerializableDataclass):
            x: int = 1

        @serializable_dataclass(on_typecheck_mismatch=ErrorMode.EXCEPT)
        class Branch(SerializableDataclass):
            opt_leaf: Leaf | None = serializable_field(default=None)
            plain_after: str = "hi"
            _: dataclasses.KW_ONLY
            required_kw: int

        b1 = Branch(opt_leaf=Leaf(x=9), required_kw=3)
        assert b1.plain_after == "hi"
        ser1 = b1.serialize()
        assert "_" not in ser1
        loaded1 = Branch.load(json.loads(json.dumps(ser1)))
        assert loaded1 == b1
        assert isinstance(loaded1.opt_leaf, Leaf)

        b2 = Branch(required_kw=4)
        assert b2.opt_leaf is None
        loaded2 = Branch.load(json.loads(json.dumps(b2.serialize())))
        assert loaded2 == b2
