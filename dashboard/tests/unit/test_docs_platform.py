"""Platform docs: architecture diagram, sizing table and parameter coverage."""
import re
from pathlib import Path

import pytest
from defusedxml import ElementTree as ET

DOCS = Path(__file__).resolve().parents[3] / "docs"
SVG_NS = "{http://www.w3.org/2000/svg}"

PLATFORM_PARAMS = [
    "KmsKeyArn",
    "UsePrivateSubnets",
    "UseNatGateway",
    "CreateVpcEndpoints",
    "WafRateLimit",
    "LogRetentionDays",
    "WebFunctionMemory",
    "WebProvisionedConcurrency",
    "WebReservedConcurrency",
]

SIZING_ROWS = [
    ("10 × 4", "40", "2", "5", "1.2", "2"),
    ("100 × 4", "400", "5", "10", "4.7", "21"),
    ("500 × 4", "2,000", "20", "30", "5.8", "105"),
    ("1,000 × 4", "4,000", "40", "50", "5.8", "210"),
    ("10 × 17", "170", "2", "5", "5.0", "9"),
    ("100 × 17", "1,700", "20", "30", "5.0", "89"),
    ("500 × 17", "8,500", "100", "120", "5.0", "446"),
    ("1,000 × 17", "17,000", "200", "220", "5.0", "893"),
]


def _read(name):
    return (DOCS / name).read_text(encoding="utf-8")


def test_architecture_svg_is_well_formed_with_title_and_desc():
    root = ET.parse(DOCS / "architecture.svg").getroot()
    assert root.tag == SVG_NS + "svg"
    title = root.find(SVG_NS + "title")
    assert title is not None and title.text.strip()
    desc = root.find(SVG_NS + "desc")
    assert desc is not None and desc.text.strip()


def test_architecture_svg_shows_the_main_components():
    text = " ".join(t for t in ET.parse(DOCS / "architecture.svg").getroot().itertext())
    for component in ("API Gateway", "Lambda authorizer", "Lambda web", "WAF", "Cognito", "NAT gateway",
                      "VPC endpoints", "DynamoDB", "SQS", "Lambda", "Secrets Manager",
                      "KMS", "SNS", "CloudWatch", "S3", "QuotaWarden-Direct-", "ExternalId"):
        assert component in text, component


def test_architecture_svg_has_no_external_references():
    svg = _read("architecture.svg")
    assert "<image" not in svg
    assert "xlink:href" not in svg
    assert not re.search(r'href="https?:', svg)


def test_sizing_has_the_eight_rows():
    sizing = _read("sizing.md")
    for row in SIZING_ROWS:
        line = "| " + " | ".join(row) + " |"
        assert line in sizing, line


def test_sizing_labels_figures_as_estimates():
    sizing = _read("sizing.md").lower()
    assert "estimate" in sizing
    assert "210 s" in sizing


@pytest.mark.parametrize("param", PLATFORM_PARAMS)
def test_docs_mention_platform_parameter(param):
    docs = "".join(_read(n) for n in ("architecture.md", "cost-estimates.md", "sizing.md"))
    assert param in docs


def test_architecture_md_covers_required_sections():
    arch = _read("architecture.md")
    for needle in ("## Network defaults", "## Exposure model", "## Encryption",
                   "## Monitoring", "### EMF metric contract", "## Log retention",
                   "## Access logs", "--purge", "DispatchSkipped",
                   "CycleDurationSeconds", "cloudwatch.amazonaws.com", "architecture.svg"):
        assert needle in arch, needle


def test_cost_estimates_link_sizing():
    assert "(sizing.md)" in _read("cost-estimates.md")


def test_mermaid_lists_the_same_components():
    mmd = _read("architecture.mmd")
    for component in ("NAT gateway", "VPC endpoints", "KMS", "S3", "API Gateway",
                      "Lambda authorizer", "Lambda web", "QuotaWarden-Direct-"):
        assert component in mmd, component
    assert "CloudFront" not in mmd and "ALB" not in mmd


def test_no_cloudfront_or_alb_in_the_diagram():
    text = " ".join(t for t in ET.parse(DOCS / "architecture.svg").getroot().itertext())
    assert "CloudFront" not in text and "ALB" not in text
