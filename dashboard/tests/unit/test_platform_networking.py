"""Private networking by default with VPC endpoints and an
optional NAT gateway (01-networking.yaml)."""
from __future__ import annotations

from tests.unit.test_web_tier_isolation import _template

INTERFACE_SERVICES = {
    "sqs", "sts", "secretsmanager", "logs", "ecr.api", "ecr.dkr", "kms", "sns", "monitoring",
}


def _net():
    return _template("01-networking.yaml")


def _endpoints(kind):
    return {
        name: r for name, r in _net()["Resources"].items()
        if r.get("Type") == "AWS::EC2::VPCEndpoint"
        and r["Properties"].get("VpcEndpointType") == kind
    }


def _service(endpoint):
    prefix = "com.amazonaws.${AWS::Region}."
    name = endpoint["Properties"]["ServiceName"]
    assert name.startswith(prefix), name
    return name[len(prefix):]


def test_defaults_are_private_with_nat_and_endpoints():
    params = _net()["Parameters"]
    assert params["UsePrivateSubnets"]["Default"] == "true"
    assert params["UseNatGateway"]["Default"] == "true"
    assert params["CreateVpcEndpoints"]["Default"] == "true"
    for key in ("UseNatGateway", "CreateVpcEndpoints"):
        assert set(params[key]["AllowedValues"]) == {"true", "false"}


def test_interface_endpoints_cover_exactly_the_aws_apis():
    eps = _endpoints("Interface")
    assert {_service(e) for e in eps.values()} == INTERFACE_SERVICES
    for name, ep in eps.items():
        props = ep["Properties"]
        assert ep["Condition"] == "CreateEndpoints", name
        assert props["PrivateDnsEnabled"] is True, name
        assert props["SubnetIds"] == ["PrivateSubnet1", "PrivateSubnet2"], name
        assert props["SecurityGroupIds"] == ["VpcEndpointSecurityGroup"], name


def test_gateway_endpoints_on_the_private_route_table():
    eps = _endpoints("Gateway")
    assert {_service(e) for e in eps.values()} == {"s3", "dynamodb"}
    for name, ep in eps.items():
        assert ep["Condition"] == "CreatePrivate", name
        assert ep["Properties"]["RouteTableIds"] == ["PrivateRouteTable"], name


def test_endpoint_sg_allows_only_https_from_the_tasks():
    sg = _net()["Resources"]["VpcEndpointSecurityGroup"]
    assert sg["Condition"] == "CreateEndpoints"
    rules = sg["Properties"]["SecurityGroupIngress"]
    assert len(rules) == 1
    rule = rules[0]
    assert (rule["IpProtocol"], rule["FromPort"], rule["ToPort"]) == ("tcp", 443, 443)
    assert rule["SourceSecurityGroupId"] == "TaskSecurityGroup"
    assert "CidrIp" not in rule and rule["Description"]


def test_no_ingress_from_the_internet():
    resources = _net()["Resources"]
    rules = [r["Properties"] for r in resources.values()
             if r.get("Type") == "AWS::EC2::SecurityGroupIngress"]
    for r in resources.values():
        if r.get("Type") == "AWS::EC2::SecurityGroup":
            rules += r["Properties"].get("SecurityGroupIngress", [])
    assert rules
    for rule in rules:
        assert rule.get("CidrIp") != "0.0.0.0/0"
        assert rule.get("CidrIpv6") != "::/0"


def test_nat_is_optional_and_only_with_created_private_subnets():
    t = _net()
    conditions = t["Conditions"]
    assert conditions["CreateNat"] == ["CreatePrivate", ["UseNatGateway", "true"]]
    assert conditions["CreateEndpoints"] == ["CreatePrivate", ["CreateVpcEndpoints", "true"]]
    for name in ("NatEip", "NatGateway", "PrivateRoute"):
        assert t["Resources"][name]["Condition"] == "CreateNat", name


def test_tasks_stay_public_in_an_existing_vpc_without_private_subnets():
    t = _net()
    assert t["Conditions"]["TasksPrivate"] == [
        "UsePrivate", ["CreateVpc", "HasExistingPrivateSubnets"],
    ]
    assert t["Outputs"]["TaskSubnetIds"]["Value"][0] == "TasksPrivate"
    assert t["Outputs"]["TaskAssignPublicIp"]["Value"] == ["TasksPrivate", "DISABLED", "ENABLED"]
