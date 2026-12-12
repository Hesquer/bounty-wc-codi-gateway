"""AWS CDK stack for the serverless CoDi payment gateway."""

from __future__ import annotations

from pathlib import Path

import aws_cdk as cdk
from aws_cdk import (
    Duration,
    RemovalPolicy,
    Stack,
    aws_apigatewayv2 as apigwv2,
    aws_apigatewayv2_integrations as integrations,
    aws_dynamodb as dynamodb,
    aws_iam as iam,
    aws_lambda as lambda_,
    aws_logs as logs,
)
from constructs import Construct

_DEFAULT_LAMBDA_BUILD_DIR = Path(__file__).resolve().parents[1] / "lambda_build"
_DEFAULT_SSM_PREFIX = "/codi-gateway"
_DEFAULT_PEY_API_BASE_URL = "https://api.pey.mx"

_REMOVAL_POLICIES: dict[str, RemovalPolicy] = {
    "DESTROY": RemovalPolicy.DESTROY,
    "RETAIN": RemovalPolicy.RETAIN,
    "SNAPSHOT": RemovalPolicy.SNAPSHOT,
}


def _resolve_removal_policy(scope: Construct) -> RemovalPolicy:
    raw = scope.node.try_get_context("removalPolicy")
    if not raw:
        return RemovalPolicy.DESTROY
    key = str(raw).strip().upper()
    if key not in _REMOVAL_POLICIES:
        raise ValueError(f"Unsupported removalPolicy context value: {raw!r}")
    return _REMOVAL_POLICIES[key]


def _normalize_ssm_prefix(raw: str | None) -> str:
    cleaned = (raw or _DEFAULT_SSM_PREFIX).strip()
    if not cleaned:
        return _DEFAULT_SSM_PREFIX
    normalized = "/" + cleaned.strip("/")
    return normalized if normalized != "/" else _DEFAULT_SSM_PREFIX


class CodiGatewayStack(Stack):
    """Serverless CoDi gateway stack: DynamoDB, 3 Python 3.12 Lambdas, HTTP API, and SSM IAM."""

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        ssm_param_prefix: str | None = None,
        pey_api_base_url: str | None = None,
        lambda_asset_path: str | Path | None = None,
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        removal_policy = _resolve_removal_policy(self)
        resolved_ssm_prefix = _normalize_ssm_prefix(
            ssm_param_prefix or self.node.try_get_context("ssmParamPrefix")
        )
        resolved_pey_base_url = str(
            pey_api_base_url
            or self.node.try_get_context("peyApiBaseUrl")
            or _DEFAULT_PEY_API_BASE_URL
        ).rstrip("/")

        asset_dir = Path(lambda_asset_path) if lambda_asset_path else _DEFAULT_LAMBDA_BUILD_DIR
        if not asset_dir.is_dir():
            raise FileNotFoundError(
                f"Lambda bundle directory not found: {asset_dir}. "
                "Run 'cdk/.venv/bin/python cdk/scripts/bundle_lambdas.py' first."
            )

        # ------------------------------------------------------------------
        # DynamoDB Tables
        # ------------------------------------------------------------------
        self.charges_table = dynamodb.Table(
            self,
            "CodiChargesTable",
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            partition_key=dynamodb.Attribute(
                name="chargeId",
                type=dynamodb.AttributeType.STRING,
            ),
            removal_policy=removal_policy,
        )

        for index_name, attr_name in (
            ("numRef-index", "numRef"),
            ("codiQrId-index", "codiQrId"),
            ("providerTxId-index", "providerTxId"),
        ):
            self.charges_table.add_global_secondary_index(
                index_name=index_name,
                partition_key=dynamodb.Attribute(
                    name=attr_name,
                    type=dynamodb.AttributeType.STRING,
                ),
                projection_type=dynamodb.ProjectionType.ALL,
            )

        self.events_table = dynamodb.Table(
            self,
            "WebhookEventsTable",
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            partition_key=dynamodb.Attribute(
                name="eventKey",
                type=dynamodb.AttributeType.STRING,
            ),
            time_to_live_attribute="ttl",
            removal_policy=removal_policy,
        )

        # ------------------------------------------------------------------
        # Lambda Functions (Python 3.12 x86_64)
        # ------------------------------------------------------------------
        lambda_code = lambda_.Code.from_asset(str(asset_dir))
        shared_env = {
            "CHARGES_TABLE_NAME": self.charges_table.table_name,
            "EVENTS_TABLE_NAME": self.events_table.table_name,
            "SSM_PARAM_PREFIX": resolved_ssm_prefix,
            "PEY_API_BASE_URL": resolved_pey_base_url,
        }

        ssm_param_arn = self.format_arn(
            service="ssm",
            resource="parameter",
            resource_name=f"{resolved_ssm_prefix.lstrip('/')}/*",
        )
        ssm_policy = iam.PolicyStatement(
            actions=[
                "ssm:GetParameter",
                "ssm:GetParameters",
                "ssm:GetParametersByPath",
            ],
            resources=[ssm_param_arn],
        )
        kms_policy = iam.PolicyStatement(
            actions=["kms:Decrypt"],
            resources=[
                self.format_arn(
                    service="kms",
                    resource="key",
                    resource_name="*",
                )
            ],
            conditions={
                "StringEquals": {
                    "kms:ViaService": f"ssm.{self.region}.amazonaws.com",
                }
            },
        )

        def _make_lambda(fn_id: str, handler: str, description: str) -> lambda_.Function:
            log_group = logs.LogGroup(
                self,
                f"{fn_id}LogGroup",
                retention=logs.RetentionDays.TWO_WEEKS,
                removal_policy=removal_policy,
            )
            fn = lambda_.Function(
                self,
                fn_id,
                runtime=lambda_.Runtime.PYTHON_3_12,
                architecture=lambda_.Architecture.X86_64,
                handler=handler,
                code=lambda_code,
                timeout=Duration.seconds(15),
                memory_size=256,
                environment=shared_env,
                log_group=log_group,
                description=description,
            )
            fn.add_to_role_policy(ssm_policy)
            fn.add_to_role_policy(kms_policy)
            return fn

        self.create_charge_fn = _make_lambda(
            "CreateChargeFn",
            "create_charge.handler",
            "Create CoDi QR or Push Notification charge via Pey API",
        )
        self.pey_webhook_fn = _make_lambda(
            "PeyWebhookFn",
            "pey_webhook.handler",
            "Verify Pey Standard Webhooks, reconcile DynamoDB, and send signed merchant callback",
        )
        self.get_charge_fn = _make_lambda(
            "GetChargeFn",
            "get_charge.handler",
            "Poll CoDi charge status with dynamic expiration grace window",
        )

        self.charges_table.grant_write_data(self.create_charge_fn)
        self.charges_table.grant_read_write_data(self.pey_webhook_fn)
        self.events_table.grant_read_write_data(self.pey_webhook_fn)
        self.charges_table.grant_read_data(self.get_charge_fn)

        # ------------------------------------------------------------------
        # API Gateway HTTP API ($default auto-deploy stage)
        # ------------------------------------------------------------------
        self.http_api = apigwv2.HttpApi(
            self,
            "CodiGatewayHttpApi",
            api_name="codi-payment-gateway",
            create_default_stage=True,
        )

        self.http_api.add_routes(
            path="/charges",
            methods=[apigwv2.HttpMethod.POST],
            integration=integrations.HttpLambdaIntegration(
                "CreateChargeIntegration",
                self.create_charge_fn,
            ),
        )
        self.http_api.add_routes(
            path="/webhooks/pey",
            methods=[apigwv2.HttpMethod.POST],
            integration=integrations.HttpLambdaIntegration(
                "PeyWebhookIntegration",
                self.pey_webhook_fn,
            ),
        )
        self.http_api.add_routes(
            path="/charges/{chargeId}",
            methods=[apigwv2.HttpMethod.GET],
            integration=integrations.HttpLambdaIntegration(
                "GetChargeIntegration",
                self.get_charge_fn,
            ),
        )

        # ------------------------------------------------------------------
        # CloudFormation Outputs
        # ------------------------------------------------------------------
        cdk.CfnOutput(
            self,
            "ApiBaseUrl",
            value=self.http_api.api_endpoint,
            description="Base URL of the CoDi payment gateway HTTP API (without trailing slash)",
        )
        cdk.CfnOutput(
            self,
            "PeyWebhookUrl",
            value=f"{self.http_api.api_endpoint}/webhooks/pey",
            description="Webhook endpoint URL to configure in Pey dashboard",
        )
        cdk.CfnOutput(
            self,
            "ChargesTableName",
            value=self.charges_table.table_name,
            description="DynamoDB table storing CoDi charges",
        )
        cdk.CfnOutput(
            self,
            "EventsTableName",
            value=self.events_table.table_name,
            description="DynamoDB table storing webhook idempotency & orphan events",
        )
        cdk.CfnOutput(
            self,
            "SsmParamPrefix",
            value=resolved_ssm_prefix,
            description="SSM Parameter Store prefix for gateway secrets",
        )
