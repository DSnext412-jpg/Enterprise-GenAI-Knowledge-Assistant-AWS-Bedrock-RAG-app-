#!/usr/bin/env python
"""Upload a local folder of documents to the ingestion bucket.

Objects are written under ``documents/`` (the prefix the S3 event notification
watches), so ingestion starts automatically. Classification and group metadata
are attached as S3 user metadata and read by the ingestion pipeline.

    python scripts/upload_corpus.py --bucket atlas-dev-documents-123456789012

    # tag a confidential subset for a specific group
    python scripts/upload_corpus.py --bucket ... --path corpus/confidential \
        --classification confidential --groups hr,legal

Supported extensions: .txt .md .markdown .html .htm .json .csv .log .pdf
(PDF needs ``pypdf`` in the ingestion Lambda; see docs/DEPLOYMENT.md.)
"""

from __future__ import annotations

import argparse
import mimetypes
import os
import sys
from pathlib import Path

SKIP_NAMES = {".DS_Store", "Thumbs.db"}
SUPPORTED = {".txt", ".md", ".markdown", ".html", ".htm", ".json", ".csv", ".log", ".pdf"}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--bucket", default=os.getenv("DOCUMENT_BUCKET", ""), help="target S3 bucket")
    parser.add_argument("--path", default="corpus", help="local folder or single file (default: corpus)")
    parser.add_argument("--prefix", default="documents/", help="key prefix inside the bucket")
    parser.add_argument("--classification", default="internal", choices=["public", "internal", "confidential", "restricted"])
    parser.add_argument("--groups", default="everyone", help="comma-separated allowed groups")
    parser.add_argument("--owner", default="", help="owner recorded in document metadata")
    parser.add_argument("--department", default="", help="department recorded in document metadata")
    parser.add_argument("--region", default=os.getenv("AWS_REGION") or "us-east-1")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if not args.bucket:
        print("--bucket is required (or set DOCUMENT_BUCKET)", file=sys.stderr)
        return 2

    root = Path(args.path)
    if not root.exists():
        print(f"Path not found: {root}", file=sys.stderr)
        return 2

    files = [root] if root.is_file() else [
        path for path in root.rglob("*")
        if path.is_file()
        and path.name not in SKIP_NAMES
        and not any(part.startswith(".") for part in path.relative_to(root).parts)
        and path.suffix.lower() in SUPPORTED
    ]
    if not files:
        print(f"No supported documents found under {root}", file=sys.stderr)
        return 1

    prefix = args.prefix if args.prefix.endswith("/") else args.prefix + "/"
    metadata = {
        "classification": args.classification,
        "allowed-groups": args.groups,
    }
    if args.owner:
        metadata["owner"] = args.owner
    if args.department:
        metadata["department"] = args.department

    if args.dry_run:
        for path in files:
            key = prefix + (path.name if root.is_file() else path.relative_to(root).as_posix())
            print(f"would upload {path} -> s3://{args.bucket}/{key}")
        return 0

    try:
        import boto3
        from botocore.exceptions import BotoCoreError, ClientError
    except ImportError:
        print("boto3 is required: pip install boto3", file=sys.stderr)
        return 2

    s3 = boto3.client("s3", region_name=args.region)
    uploaded = 0
    failed = 0
    for path in files:
        relative = path.name if root.is_file() else path.relative_to(root).as_posix()
        key = prefix + relative
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        try:
            s3.upload_file(
                str(path),
                args.bucket,
                key,
                ExtraArgs={"ContentType": content_type, "Metadata": metadata},
            )
            uploaded += 1
            print(f"uploaded s3://{args.bucket}/{key}")
        except (ClientError, BotoCoreError, OSError) as exc:
            failed += 1
            print(f"FAILED {path}: {exc}", file=sys.stderr)

    print(f"\n{uploaded} uploaded, {failed} failed. Ingestion runs asynchronously via the S3 event.")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
