#!/usr/bin/env python
"""Verify that every model id in the configuration is usable in this account.

Foundation model ids and cross-region inference-profile ids differ by region and
change over time. Run this after deploying (or before changing ``MODEL_*``) to
catch a typo before it becomes a 500 in production.

    python scripts/check_models.py --region us-east-1

Requires ``bedrock:ListFoundationModels`` and
``bedrock:ListInferenceProfiles``. If those are denied, the script still prints
the configured ids so you can check them in the Bedrock console.
"""

from __future__ import annotations

import argparse
import os
import sys

DEFAULT_MODELS = {
    "MODEL_FAST": "amazon.nova-micro-v1:0",
    "MODEL_BALANCED": "amazon.nova-lite-v1:0",
    "MODEL_DEEP": "us.anthropic.claude-sonnet-4-20250514-v1:0",
    "MODEL_JUDGE": "us.anthropic.claude-3-5-haiku-20241022-v1:0",
    "EMBEDDING_MODEL_ID": "amazon.titan-embed-text-v2:0",
    "RERANK_MODEL_ID": "amazon.rerank-v1:0",
}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--region", default=os.getenv("AWS_REGION") or os.getenv("AWS_DEFAULT_REGION") or "us-east-1")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args()

    try:
        import boto3
        from botocore.exceptions import BotoCoreError, ClientError
    except ImportError:
        print("boto3 is required: pip install boto3", file=sys.stderr)
        return 2

    client = boto3.client("bedrock", region_name=args.region)
    configured = {name: os.getenv(name, default) for name, default in DEFAULT_MODELS.items()}

    foundation: set[str] = set()
    profiles: set[str] = set()
    errors: list[str] = []

    try:
        response = client.list_foundation_models()
        for model in response.get("modelSummaries", []):
            foundation.add(model.get("modelId", ""))
    except (ClientError, BotoCoreError) as exc:
        errors.append(f"list_foundation_models: {exc}")

    try:
        response = client.list_inference_profiles()
        for profile in response.get("inferenceProfileSummaries", []):
            profiles.add(profile.get("inferenceProfileId", ""))
    except (ClientError, BotoCoreError) as exc:
        errors.append(f"list_inference_profiles: {exc}")

    results = []
    for name, model_id in configured.items():
        if model_id in foundation:
            status = "available"
        elif model_id in profiles:
            status = "available (inference profile)"
        elif not foundation and not profiles:
            status = "unknown (listing unavailable)"
        else:
            status = "NOT FOUND"
        results.append({"setting": name, "model_id": model_id, "status": status})

    if args.json:
        import json

        print(json.dumps({"region": args.region, "results": results, "errors": errors}, indent=2))
    else:
        print(f"Region: {args.region}")
        print(f"Foundation models visible: {len(foundation)}   inference profiles visible: {len(profiles)}\n")
        for result in results:
            print(f"  {result['status']:<32} {result['setting']:<22} {result['model_id']}")
        if errors:
            print("\nWarnings:")
            for error in errors:
                print(f"  - {error}")
        if any(result["status"] == "NOT FOUND" for result in results):
            print("\nFix the NOT FOUND ids with --context modelFast=... etc., or in config.DEFAULT_MODELS.")
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
