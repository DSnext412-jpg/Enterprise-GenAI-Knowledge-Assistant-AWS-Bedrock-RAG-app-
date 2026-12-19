

from __future__ import annotations

import argparse
import os
import sys


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--user-pool-id", default=os.getenv("USER_POOL_ID", ""))
    parser.add_argument("--email", required=True)
    parser.add_argument("--group", default="employee", choices=["admin", "employee"])
    parser.add_argument("--password", default="")
    parser.add_argument("--region", default=os.getenv("AWS_REGION") or "us-east-1")
    args = parser.parse_args()

    if not args.user_pool_id:
        print("--user-pool-id is required (see the UserPoolId stack output)", file=sys.stderr)
        return 2

    try:
        import boto3
        from botocore.exceptions import BotoCoreError, ClientError
    except ImportError:
        print("boto3 is required: pip install boto3", file=sys.stderr)
        return 2

    client = boto3.client("cognito-idp", region_name=args.region)
    kwargs = {
        "UserPoolId": args.user_pool_id,
        "Username": args.email,
        "UserAttributes": [
            {"Name": "email", "Value": args.email},
            {"Name": "email_verified", "Value": "true"},
        ],
    }
    if args.password:
        kwargs["TemporaryPassword"] = args.password
        kwargs["MessageAction"] = "SUPPRESS"
    else:
        kwargs["DesiredDeliveryMediums"] = ["EMAIL"]

    try:
        response = client.admin_create_user(**kwargs)
        username = response.get("User", {}).get("Username", args.email)
        client.admin_add_user_to_group(
            UserPoolId=args.user_pool_id,
            Username=username,
            GroupName=args.group,
        )
    except (ClientError, BotoCoreError) as exc:
        print(f"Failed: {exc}", file=sys.stderr)
        return 1

    print(f"Created {username} in group '{args.group}'.")
    if args.password:
        print("The user must change this temporary password at first sign-in.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
