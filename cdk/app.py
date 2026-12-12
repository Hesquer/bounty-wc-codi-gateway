#!/usr/bin/env python3
"""AWS CDK application entrypoint for the CoDi payment gateway."""

from __future__ import annotations

import os

import aws_cdk as cdk

from stacks.codi_gateway_stack import CodiGatewayStack


def main() -> None:
    app = cdk.App()
    account = os.environ.get("CDK_DEFAULT_ACCOUNT")
    region = os.environ.get("CDK_DEFAULT_REGION") or os.environ.get("AWS_REGION") or "us-east-1"

    CodiGatewayStack(
        app,
        "CodiGatewayStack",
        env=cdk.Environment(account=account, region=region),
    )
    app.synth()


if __name__ == "__main__":
    main()
