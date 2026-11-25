"""Every CloudFormation template parses and its references resolve.

cfn-lint is not a test dependency, so this checks the mistakes that only
show up at deploy time: a !Ref, !GetAtt or ${Name} in !Sub that names no
parameter, resource or pseudo parameter, and an !If / Condition that names
no condition.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.unit.cfn_yaml import load_cfn, load_cfn_tagged

REPO = Path(__file__).resolve().parents[3]
CFN = REPO / "deploy" / "cloudformation"
TEMPLATES = sorted((CFN / "templates").glob("*.yaml")) + [CFN / "customer-trusting-role-direct.yaml"]

PSEUDO = {
    "AWS::AccountId", "AWS::NotificationARNs", "AWS::NoValue", "AWS::Partition",
    "AWS::Region", "AWS::StackId", "AWS::StackName", "AWS::URLSuffix",
}


def _load_tagged(path):
    """Intrinsic functions kept as {"Ref": x} / {"Fn::If": [...]} / {"Condition": x}."""
    return load_cfn_tagged(path.read_text())


def _sub_names(template_string, local_vars):
    for name in re.findall(r"\$\{([^}]+)\}", template_string):
        if name.startswith("!") or name in local_vars:
            continue
        yield name


def _problems(template):
    params = set(template.get("Parameters") or {})
    resources = set(template.get("Resources") or {})
    conditions = set(template.get("Conditions") or {})
    found = []

    def check_ref(name, where):
        if name not in params | resources | PSEUDO:
            found.append(f"{where}: unknown Ref {name}")

    def check_getatt(name, where):
        if name not in resources:
            found.append(f"{where}: unknown GetAtt resource {name}")

    def check_condition(name, where):
        if name not in conditions:
            found.append(f"{where}: unknown condition {name}")

    def walk(node, where):
        if isinstance(node, list):
            for item in node:
                walk(item, where)
            return
        if not isinstance(node, dict):
            return
        if len(node) == 1:
            (key, value), = node.items()
            if key == "Ref":
                check_ref(value, where)
                return
            if key == "Fn::GetAtt":
                check_getatt(value[0], where)
                return
            if key == "Condition" and isinstance(value, str):
                check_condition(value, where)
                return
            if key == "Fn::If":
                check_condition(value[0], where)
                walk(value[1:], where)
                return
            if key == "Fn::Sub":
                text, local = (value, {}) if isinstance(value, str) else (value[0], value[1])
                walk(local, where)
                for name in _sub_names(text, set(local)):
                    if "." in name:
                        check_getatt(name.split(".", 1)[0], where)
                    else:
                        check_ref(name, where)
                return
        for key, value in node.items():
            walk(value, f"{where}.{key}")

    walk(template.get("Conditions") or {}, "Conditions")
    for name, resource in (template.get("Resources") or {}).items():
        if isinstance(resource.get("Condition"), str):
            check_condition(resource["Condition"], f"Resources.{name}")
        for dep in ([resource["DependsOn"]] if isinstance(resource.get("DependsOn"), str)
                    else resource.get("DependsOn") or []):
            if dep not in resources:
                found.append(f"Resources.{name}: unknown DependsOn {dep}")
        walk(resource.get("Properties") or {}, f"Resources.{name}")
    for name, output in (template.get("Outputs") or {}).items():
        if isinstance(output.get("Condition"), str):
            check_condition(output["Condition"], f"Outputs.{name}")
        walk(output, f"Outputs.{name}")
    return found


@pytest.mark.parametrize("path", TEMPLATES, ids=lambda p: p.name)
def test_template_loads_with_the_cfn_loader(path):
    template = load_cfn(path.read_text())
    assert template["AWSTemplateFormatVersion"] == "2010-09-09"
    assert template["Resources"]


@pytest.mark.parametrize("path", TEMPLATES, ids=lambda p: p.name)
def test_template_references_resolve(path):
    assert _problems(_load_tagged(path)) == []


def test_checker_finds_broken_references():
    broken = load_cfn_tagged(
        "Parameters: {P: {Type: String}}\n"
        "Conditions: {C: !Equals [!Ref P, x]}\n"
        "Resources:\n"
        "  R:\n"
        "    Type: AWS::SNS::Topic\n"
        "    Condition: Missing\n"
        "    Properties:\n"
        "      A: !Ref Nope\n"
        "      B: !If [Gone, a, b]\n"
        "      C: !Sub \"${Unknown}-${AWS::Region}-${!Literal}\"\n"
        "      D: !GetAtt Ghost.Arn\n"
        "      E: !Sub [\"${Local}\", {Local: !Ref P}]\n"
    )
    problems = _problems(broken)
    assert len(problems) == 5, problems
    for name in ("Missing", "Nope", "Gone", "Unknown", "Ghost"):
        assert any(name in p for p in problems), name
