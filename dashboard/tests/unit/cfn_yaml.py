"""Safe YAML loading of CloudFormation templates for tests.

Both loaders are ``yaml.SafeLoader`` subclasses. They only add constructors
for the CloudFormation short-form intrinsic tags; an unknown tag still fails.

- ``load_cfn(text)``: tags are dropped and their plain value is kept
  (``!Ref X`` -> ``"X"``, ``!If [C, a, b]`` -> ``["C", "a", "b"]``,
  ``!GetAtt R.Arn`` -> ``"R.Arn"``).
- ``load_cfn_tagged(text)``: tags become the long form
  (``{"Ref": x}``, ``{"Condition": x}``, ``{"Fn::X": ...}``), with a
  ``!GetAtt R.Arn`` string split into ``["R", "Arn"]``.
"""
from __future__ import annotations

import yaml

CFN_TAGS = (
    "Ref", "Condition",
    "And", "Base64", "Cidr", "Equals", "FindInMap", "GetAtt", "GetAZs", "If", "ImportValue",
    "Join", "Length", "Not", "Or", "Select", "Split", "Sub", "ToJsonString", "Transform",
)


class CfnSafeLoader(yaml.SafeLoader):
    """SafeLoader that reads CloudFormation intrinsic tags as plain values."""


class CfnTaggedLoader(yaml.SafeLoader):
    """SafeLoader that keeps CloudFormation intrinsic tags as {"Ref": x} / {"Fn::X": ...}."""


def _value(loader, node):
    if isinstance(node, yaml.ScalarNode):
        return loader.construct_scalar(node)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    return loader.construct_mapping(node, deep=True)


def _tagged(name):
    def construct(loader, node):
        value = _value(loader, node)
        if name in ("Ref", "Condition"):
            return {name: value}
        if name == "GetAtt" and isinstance(value, str):
            value = value.split(".", 1)
        return {f"Fn::{name}": value}
    return construct


for _name in CFN_TAGS:
    CfnSafeLoader.add_constructor(f"!{_name}", _value)
    CfnTaggedLoader.add_constructor(f"!{_name}", _tagged(_name))


def _load(text: str, loader_cls):
    # Same as yaml.load(text, Loader=loader_cls) for a SafeLoader subclass,
    # which only adds constructors for the CloudFormation intrinsic tags.
    loader = loader_cls(text)
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()


def load_cfn(text: str):
    """Template as plain Python values (intrinsic tags dropped)."""
    return _load(text, CfnSafeLoader)


def load_cfn_tagged(text: str):
    """Template with intrinsic functions in their long form."""
    return _load(text, CfnTaggedLoader)
