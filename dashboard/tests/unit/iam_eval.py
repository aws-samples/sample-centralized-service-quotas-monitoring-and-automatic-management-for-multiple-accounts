"""A small IAM evaluator for the roles in 03-iam.yaml.

Enough of the IAM rules for the DynamoDB grants QuotaWarden uses: action and
resource wildcards, explicit Deny, and the condition operators the templates
use. A request is described by its action, its resource ARN and, for
DynamoDB, the attribute names it touches (``dynamodb:Attributes``) and its
``ReturnValues``. ``attributes=None`` means "unknown attributes": a statement
limited to an attribute list then never matches, so a test that does not say
which attributes it writes can't pass through an attribute-limited grant.
"""
from __future__ import annotations

import fnmatch

SUB = {"${AWS::Partition}": "aws", "${AWS::Region}": "eu-west-1",
       "${AWS::AccountId}": "111122223333", "${StackName}": "qg"}

_ANY_ATTRIBUTE = "\x00unknown-attribute"


def expand(text: str) -> str:
    for key, value in SUB.items():
        text = text.replace(key, value)
    return text


def table_arn(logical: str, index: str | None = None) -> str:
    arn = expand("arn:${AWS::Partition}:dynamodb:${AWS::Region}:${AWS::AccountId}:table/${StackName}-") + logical
    return f"{arn}/index/{index}" if index else arn


def _as_list(value) -> list:
    return [value] if isinstance(value, str) else list(value or [])


def _matches(st: dict, action: str, arn: str) -> bool:
    return (any(fnmatch.fnmatchcase(action, a) for a in _as_list(st.get("Action")))
            and any(fnmatch.fnmatchcase(arn, expand(r)) for r in _as_list(st.get("Resource"))))


def _condition_holds(condition: dict, context: dict) -> bool:
    """Every operator block must hold (IAM ANDs them)."""
    for operator, block in condition.items():
        for key, expected in block.items():
            expected = [expand(str(v)) for v in _as_list(expected)]
            present = key in context
            value = context.get(key)
            if operator == "ForAllValues:StringEquals":
                ok = (not present) or all(v in expected for v in _as_list(value))
            elif operator == "ForAnyValue:StringEquals":
                ok = present and any(v in expected for v in _as_list(value))
            elif operator == "StringEquals":
                ok = present and str(value) in expected
            elif operator == "StringEqualsIfExists":
                ok = (not present) or str(value) in expected
            elif operator == "Null":
                ok = (not present) == (expected == ["true"])
            else:
                raise AssertionError(f"iam_eval does not know the operator {operator}")
            if not ok:
                return False
    return True


def _context(action: str, attributes, return_values) -> dict:
    context: dict = {}
    if action.startswith("dynamodb:") and action not in ("dynamodb:DescribeTable",):
        context["dynamodb:Attributes"] = (
            [_ANY_ATTRIBUTE] if attributes is None else sorted(attributes))
        if return_values is not None:
            context["dynamodb:ReturnValues"] = return_values
    return context


def allows(statements: list[dict], action: str, arn: str, *, attributes=None,
           return_values: str | None = None, context: dict | None = None) -> bool:
    """True when some Allow matches (conditions included) and no Deny does.

    ``context`` adds request-context keys, e.g. ``kms:ViaService``."""
    context = {**_context(action, attributes, return_values), **(context or {})}

    def applies(st):
        return _matches(st, action, arn) and _condition_holds(st.get("Condition") or {}, context)

    allowed = any(st["Effect"] == "Allow" and applies(st) for st in statements)
    denied = any(st["Effect"] == "Deny" and applies(st) for st in statements)
    return allowed and not denied
