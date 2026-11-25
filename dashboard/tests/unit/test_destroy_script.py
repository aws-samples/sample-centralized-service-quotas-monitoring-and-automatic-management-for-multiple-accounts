"""destroy.sh must remove every stack deploy.sh creates."""

from __future__ import annotations

import re

from tests.unit.test_web_tier_isolation import REPO

SCRIPTS = REPO / "deploy" / "scripts"


def _stacks(script: str, pattern: str) -> set[str]:
    return set(re.findall(pattern, (SCRIPTS / script).read_text()))


def test_destroy_covers_every_deployed_stack():
    deployed = _stacks("deploy.sh", r'"\$\{STACK_PREFIX\}-([a-z-]+)"\s*\\?\n\s*"StackName=')
    deployed |= _stacks("deploy.sh", r'deploy_stack \\\n\s*"[^"]+"\s*\\\n\s*"\$\{STACK_PREFIX\}-([a-z-]+)"')
    destroyed = _stacks("destroy.sh", r'delete_stack "\$\{STACK_PREFIX\}-([a-z-]+)"')
    assert deployed, "could not parse deploy.sh stack names"
    assert deployed <= destroyed, f"not destroyed: {sorted(deployed - destroyed)}"


def test_networking_deleted_after_lambda_eni_cleanup_and_database_last():
    text = (SCRIPTS / "destroy.sh").read_text()
    calls = re.findall(r'delete_stack "\$\{STACK_PREFIX\}-([a-z-]+)"', text)
    # The tracking stack is created last by deploy.sh, so it goes first.
    assert calls[:3] == ["tracking", "monitoring", "service"]
    assert calls[-2:] == ["networking", "database"]
    assert text.index("AWS Lambda VPC ENI") < text.index('delete_stack "${STACK_PREFIX}-networking"')
    assert "CloudFront" not in text
    assert "for attempt in $(seq 1 20)" in text
    # SGs reference each other, so ingress rules go first.
    assert text.index("revoke-security-group-ingress") < text.index("aws ec2 delete-security-group --group-id")
