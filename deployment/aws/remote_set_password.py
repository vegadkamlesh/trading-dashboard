"""Privately create the single Cognito dashboard owner from an interactive terminal."""
from __future__ import annotations

import argparse
import getpass
import sys

import boto3
from botocore.exceptions import BotoCoreError, ClientError


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", default="trading-deploy")
    parser.add_argument("--region", default="ap-south-1")
    parser.add_argument("--stack", default="trading-dashboard-remote")
    args = parser.parse_args()

    if not sys.stdin.isatty() or not sys.stderr.isatty():
        raise SystemExit("Run this command in an interactive terminal; password input must be hidden.")

    session = boto3.Session(profile_name=args.profile, region_name=args.region)
    stack = session.client("cloudformation").describe_stacks(StackName=args.stack)["Stacks"][0]
    outputs = {item["OutputKey"]: item["OutputValue"] for item in stack["Outputs"]}
    pool_id = outputs["UserPoolId"]
    cognito = session.client("cognito-idp")
    try:
        cognito.admin_get_user(UserPoolId=pool_id, Username="owner")
    except cognito.exceptions.UserNotFoundException:
        pass
    else:
        raise SystemExit("Owner already exists; this setup command will not change an existing password.")

    print("Choose a NEW dashboard password (not your Dhan password).")
    print("Use at least 16 characters, with uppercase, lowercase, a number and a symbol.")
    password = getpass.getpass("Dashboard password: ")
    confirmation = getpass.getpass("Confirm password: ")
    if not password or password != confirmation:
        raise SystemExit("Passwords did not match; no account was created.")
    created = False
    try:
        cognito.admin_create_user(
            UserPoolId=pool_id, Username="owner", TemporaryPassword=password, MessageAction="SUPPRESS"
        )
        created = True
        cognito.admin_add_user_to_group(
            UserPoolId=pool_id, Username="owner", GroupName="dashboard-operators"
        )
        cognito.admin_set_user_password(
            UserPoolId=pool_id, Username="owner", Password=password, Permanent=True
        )
    except (BotoCoreError, ClientError) as exc:
        if isinstance(exc, ClientError):
            code = exc.response.get("Error", {}).get("Code", "AWS error")
        else:
            code = type(exc).__name__
        if created:
            try:
                cognito.admin_delete_user(UserPoolId=pool_id, Username="owner")
            except (BotoCoreError, ClientError):
                raise SystemExit(
                    f"Dashboard setup failed ({code}), and the incomplete owner could not be removed. "
                    "Ask the administrator to inspect it before retrying."
                ) from None
        raise SystemExit(
            f"Dashboard setup failed ({code}); check whether owner exists before retrying."
        ) from None
    finally:
        password = confirmation = ""
    print("Dashboard owner created. Username: owner")
    print("Open the dashboard URL and enroll a NEW authenticator entry when AWS prompts you.")
    print("Never share your dashboard password, QR code, secret key, or one-time codes.")


if __name__ == "__main__":
    main()
