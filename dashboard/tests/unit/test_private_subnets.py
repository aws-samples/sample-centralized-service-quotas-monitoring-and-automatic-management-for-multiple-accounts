"""Private-subnets mode for the ECS tasks.

Default: UsePrivateSubnets=true, so the tasks run in
private subnets with no public IP, VPC endpoints and an optional NAT gateway;
the internal ALB stays in the public subnets. "false" puts the tasks in public subnets.
"""

from __future__ import annotations

from tests.unit.test_web_tier_isolation import REPO, _template


def _net():
    return _template("01-networking.yaml")


def _svc():
    return _template("04-service.yaml")


def test_private_mode_is_on_by_default():
    params = _net()["Parameters"]
    assert params["UsePrivateSubnets"]["Default"] == "true"
    assert set(params["UsePrivateSubnets"]["AllowedValues"]) == {"true", "false"}
    svc_params = _svc()["Parameters"]
    assert svc_params["TaskAssignPublicIp"]["Default"] == "ENABLED"
    assert svc_params["TaskSubnetIds"]["Default"] == ""


def test_private_resources_only_created_in_private_mode():
    resources = _net()["Resources"]
    for name in (
        "PrivateSubnet1", "PrivateSubnet2",
        "PrivateRouteTable",
        "PrivateSubnet1RouteAssoc", "PrivateSubnet2RouteAssoc",
    ):
        assert resources[name]["Condition"] == "CreatePrivate", name
    for name in ("NatEip", "NatGateway", "PrivateRoute"):
        assert resources[name]["Condition"] == "CreateNat", name
    assert resources["PrivateSubnet1"]["Properties"]["MapPublicIpOnLaunch"] is False
    assert resources["PrivateSubnet2"]["Properties"]["MapPublicIpOnLaunch"] is False


def test_private_route_goes_through_nat_not_igw():
    route = _net()["Resources"]["PrivateRoute"]["Properties"]
    assert route["NatGatewayId"] == "NatGateway"
    assert "GatewayId" not in route
    nat = _net()["Resources"]["NatGateway"]["Properties"]
    assert nat["SubnetId"] == "PublicSubnet1"


def test_networking_outputs_task_subnets_and_public_ip_setting():
    outputs = _net()["Outputs"]
    assert "TaskSubnetIds" in outputs
    assert outputs["TaskAssignPublicIp"]["Value"] == ["TasksPrivate", "DISABLED", "ENABLED"]


def _service_network_configs():
    resources = _svc()["Resources"]
    configs = []
    for res in resources.values():
        if res.get("Type") == "AWS::ECS::Service":
            configs.append(res["Properties"]["NetworkConfiguration"]["AwsvpcConfiguration"])
    return configs


def test_ecs_services_use_task_subnets_and_parameterised_public_ip():
    configs = _service_network_configs()
    assert len(configs) == 1  # the scheduler (the web tier is Lambda)
    for cfg in configs:
        assert cfg["AssignPublicIp"] == "TaskAssignPublicIp"
        assert cfg["Subnets"] == ["HasTaskSubnets", "TaskSubnetIds", "PublicSubnetIds"]


def test_web_functions_join_the_task_subnets_when_private():
    t = _svc()
    assert t["Conditions"]["WebInVpc"] == ["TaskAssignPublicIp", "DISABLED"]
    for name in ("WebFunction", "WebAuthorizerFunction"):
        cond, cfg, no_value = t["Resources"][name]["Properties"]["VpcConfig"]
        assert cond == "WebInVpc" and no_value == "AWS::NoValue", name
        assert cfg["SubnetIds"] == ["HasTaskSubnets", "TaskSubnetIds", "PublicSubnetIds"], name
        assert cfg["SecurityGroupIds"] == ["TaskSecurityGroupId"], name
    assert not any(r.get("Type", "").startswith("AWS::ElasticLoadBalancingV2::") for r in t["Resources"].values())


def test_deploy_passes_private_mode_to_both_stacks():
    deploy = (REPO / "deploy" / "scripts" / "deploy.sh").read_text()
    assert 'USE_PRIVATE_SUBNETS="$(get_param_or UsePrivateSubnets true)"' in deploy
    assert deploy.count('"UsePrivateSubnets=${USE_PRIVATE_SUBNETS}"') == 1
    assert deploy.count('"TaskSubnetIds=${TASK_SUBNET_IDS}"') == 2
    assert deploy.count('"TaskAssignPublicIp=${TASK_ASSIGN_PUBLIC_IP}"') == 2
