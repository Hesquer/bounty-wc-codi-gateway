"""CDK assertions tests for CodiGatewayStack and bundle verification."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import aws_cdk as cdk
from aws_cdk import assertions
from aws_cdk.assertions import Match

CDK_DIR = Path(__file__).resolve().parents[1]
if str(CDK_DIR) not in sys.path:
    sys.path.insert(0, str(CDK_DIR))

from scripts import bundle_lambdas  # noqa: E402


def _ensure_lambda_build() -> Path:
    build_dir = CDK_DIR / "lambda_build"
    if not (build_dir / "standardwebhooks" / "__init__.py").is_file():
        bundle_lambdas.build_bundle(build_dir)
    return build_dir


def _synth_template(
    *,
    region: str = "us-east-1",
    account: str | None = None,
    context: dict[str, Any] | None = None,
    **stack_kwargs: Any,
) -> tuple[cdk.Stack, assertions.Template]:
    _ensure_lambda_build()
    from stacks.codi_gateway_stack import CodiGatewayStack

    app = cdk.App(context=context or {})
    env = cdk.Environment(account=account, region=region)
    stack = CodiGatewayStack(app, "CodiGatewayStack", env=env, **stack_kwargs)
    return stack, assertions.Template.from_stack(stack)


def test_dynamodb_tables_have_pay_per_request_gsis_ttl_and_removal_policy() -> None:
    _, template = _synth_template()

    template.resource_count_is("AWS::DynamoDB::Table", 2)

    # CodiChargesTable: PAY_PER_REQUEST, PK chargeId, 3 GSIs, no TTL, DeletionPolicy Delete
    template.has_resource(
        "AWS::DynamoDB::Table",
        {
            "DeletionPolicy": "Delete",
            "Properties": {
                "BillingMode": "PAY_PER_REQUEST",
                "KeySchema": [{"AttributeName": "chargeId", "KeyType": "HASH"}],
                "AttributeDefinitions": Match.array_with(
                    [
                        {"AttributeName": "chargeId", "AttributeType": "S"},
                        {"AttributeName": "numRef", "AttributeType": "S"},
                        {"AttributeName": "codiQrId", "AttributeType": "S"},
                        {"AttributeName": "providerTxId", "AttributeType": "S"},
                    ]
                ),
                "GlobalSecondaryIndexes": Match.array_equals(
                    [
                        {
                            "IndexName": "numRef-index",
                            "KeySchema": [{"AttributeName": "numRef", "KeyType": "HASH"}],
                            "Projection": {"ProjectionType": "ALL"},
                        },
                        {
                            "IndexName": "codiQrId-index",
                            "KeySchema": [{"AttributeName": "codiQrId", "KeyType": "HASH"}],
                            "Projection": {"ProjectionType": "ALL"},
                        },
                        {
                            "IndexName": "providerTxId-index",
                            "KeySchema": [{"AttributeName": "providerTxId", "KeyType": "HASH"}],
                            "Projection": {"ProjectionType": "ALL"},
                        },
                    ]
                ),
                "TimeToLiveSpecification": Match.absent(),
            },
        },
    )

    # WebhookEventsTable: PAY_PER_REQUEST, PK eventKey, TTL attribute 'ttl', DeletionPolicy Delete
    template.has_resource(
        "AWS::DynamoDB::Table",
        {
            "DeletionPolicy": "Delete",
            "Properties": {
                "BillingMode": "PAY_PER_REQUEST",
                "KeySchema": [{"AttributeName": "eventKey", "KeyType": "HASH"}],
                "AttributeDefinitions": [{"AttributeName": "eventKey", "AttributeType": "S"}],
                "TimeToLiveSpecification": {"AttributeName": "ttl", "Enabled": True},
            },
        },
    )


def test_dynamodb_removal_policy_respects_retain_context() -> None:
    _, template = _synth_template(context={"removalPolicy": "RETAIN"})
    tables = template.find_resources("AWS::DynamoDB::Table")
    assert len(tables) == 2
    for resource in tables.values():
        assert resource["DeletionPolicy"] == "Retain"
        assert resource["UpdateReplacePolicy"] == "Retain"


def test_lambda_functions_runtime_architecture_limits_handlers_and_env() -> None:
    _, template = _synth_template()

    template.resource_count_is("AWS::Lambda::Function", 3)

    tables = template.find_resources("AWS::DynamoDB::Table")
    charges_logical_id = next(
        lid
        for lid, res in tables.items()
        if res["Properties"]["KeySchema"] == [{"AttributeName": "chargeId", "KeyType": "HASH"}]
    )
    events_logical_id = next(
        lid
        for lid, res in tables.items()
        if res["Properties"]["KeySchema"] == [{"AttributeName": "eventKey", "KeyType": "HASH"}]
    )

    expected_env = {
        "Variables": {
            "CHARGES_TABLE_NAME": {"Ref": charges_logical_id},
            "EVENTS_TABLE_NAME": {"Ref": events_logical_id},
            "SSM_PARAM_PREFIX": "/codi-gateway",
            "PEY_API_BASE_URL": "https://api.pey.mx",
        }
    }

    for handler in ("create_charge.handler", "pey_webhook.handler", "get_charge.handler"):
        template.has_resource_properties(
            "AWS::Lambda::Function",
            {
                "Runtime": "python3.12",
                "Architectures": ["x86_64"],
                "Timeout": 15,
                "MemorySize": 256,
                "Handler": handler,
                "Environment": expected_env,
            },
        )


def test_http_api_default_stage_and_three_routes() -> None:
    _, template = _synth_template()

    template.resource_count_is("AWS::ApiGatewayV2::Api", 1)
    template.has_resource_properties(
        "AWS::ApiGatewayV2::Api",
        {"ProtocolType": "HTTP"},
    )

    template.resource_count_is("AWS::ApiGatewayV2::Stage", 1)
    template.has_resource_properties(
        "AWS::ApiGatewayV2::Stage",
        {
            "StageName": "$default",
            "AutoDeploy": True,
        },
    )

    template.resource_count_is("AWS::ApiGatewayV2::Integration", 3)
    template.resource_count_is("AWS::ApiGatewayV2::Route", 3)

    for route_key in ("POST /charges", "POST /webhooks/pey", "GET /charges/{chargeId}"):
        template.has_resource_properties(
            "AWS::ApiGatewayV2::Route",
            {"RouteKey": route_key},
        )


def test_iam_policies_grant_scoped_ssm_and_dynamodb_gsi_permissions() -> None:
    _, template = _synth_template(region="us-east-1", account="123456789012")

    policies = template.find_resources("AWS::IAM::Policy")
    assert len(policies) == 3

    ssm_matched_count = 0
    kms_matched_count = 0
    all_statements: list[dict[str, Any]] = []

    for policy in policies.values():
        stmts = policy["Properties"]["PolicyDocument"]["Statement"]
        all_statements.extend(stmts)
        for stmt in stmts:
            actions = stmt.get("Action", [])
            if isinstance(actions, str):
                actions = [actions]
            if set(actions) >= {"ssm:GetParameter", "ssm:GetParameters", "ssm:GetParametersByPath"}:
                resource = stmt.get("Resource")
                assert resource == {
                    "Fn::Join": [
                        "",
                        [
                            "arn:",
                            {"Ref": "AWS::Partition"},
                            ":ssm:us-east-1:123456789012:parameter/codi-gateway/*",
                        ],
                    ]
                }
                ssm_matched_count += 1
            if "kms:Decrypt" in actions:
                cond = stmt.get("Condition", {}).get("StringEquals", {})
                assert cond.get("kms:ViaService") == "ssm.us-east-1.amazonaws.com"
                kms_matched_count += 1

    assert ssm_matched_count == 3
    assert kms_matched_count == 3

    # Verify DynamoDB GSI index/* read permissions are granted
    serialized = json.dumps(all_statements)
    assert "dynamodb:Query" in serialized
    assert "/index/*" in serialized


def test_cloudformation_outputs_match_contract() -> None:
    _, template = _synth_template()
    outputs = template.to_json().get("Outputs", {})

    for key in ("ApiBaseUrl", "PeyWebhookUrl", "ChargesTableName", "EventsTableName", "SsmParamPrefix"):
        assert key in outputs, f"Missing CloudFormation output {key}"

    apis = template.find_resources("AWS::ApiGatewayV2::Api")
    api_logical_id = next(iter(apis.keys()))

    assert outputs["ApiBaseUrl"]["Value"] == {"Fn::GetAtt": [api_logical_id, "ApiEndpoint"]}
    assert outputs["PeyWebhookUrl"]["Value"] == {
        "Fn::Join": ["", [{"Fn::GetAtt": [api_logical_id, "ApiEndpoint"]}, "/webhooks/pey"]]
    }
    assert outputs["SsmParamPrefix"]["Value"] == "/codi-gateway"


def test_lambda_bundle_contains_standardwebhooks_and_no_pycache() -> None:
    build_dir = _ensure_lambda_build()
    assert (build_dir / "standardwebhooks" / "__init__.py").is_file()
    for py_name in (
        "codi_core.py",
        "create_charge.py",
        "get_charge.py",
        "pey_webhook.py",
        "secrets_loader.py",
        "storage.py",
    ):
        assert (build_dir / py_name).is_file()
    assert list(build_dir.rglob("__pycache__")) == []
    assert list(build_dir.rglob("*.pyc")) == []


def test_smoke_test_live_helper_functions(tmp_path: Path) -> None:
    from scripts import smoke_test_live

    out = smoke_test_live._save_qr_image(
        "data:image/png;base64,iVBORw0KGgo=",
        tmp_path / "codi-test-qr.png",
    )
    assert out.is_file()
    assert out.read_bytes().startswith(b"\x89PNG")

    assert (
        smoke_test_live.main(
            [
                "--api-url",
                "https://api.example.com",
                "--token",
                "tok",
                "--mode",
                "pn",
            ]
        )
        == 2
    )
