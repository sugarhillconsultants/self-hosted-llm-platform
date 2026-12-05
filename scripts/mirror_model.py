"""Copy one pinned Hugging Face model revision into the models bucket.

    python scripts/mirror_model.py MODEL REVISION BUCKET

Run by .github/workflows/mirror.yml on a GitHub runner, so the ~15 GB comes
from Hugging Face to GitHub and enters AWS as free inbound transfer, never
through the demo VPC's NAT gateway (incident #14). One file at a time,
deleted after upload, so it fits a runner's disk. Files already in S3 with
the right size are skipped, so a rerun resumes. Exits non-zero unless every
file of the revision is in S3 with Hugging Face's size.

Layout: s3://BUCKET/hf/MODEL/REVISION/<file>, which is what the vLLM init
container syncs (k8s/vllm/deployment.yaml).
"""

from __future__ import annotations

import os
import sys
import tempfile

import boto3
from botocore.exceptions import ClientError
from huggingface_hub import HfApi, hf_hub_download


def s3_size(s3, bucket: str, key: str) -> int | None:
    try:
        return s3.head_object(Bucket=bucket, Key=key)["ContentLength"]
    except ClientError as exc:
        if exc.response["Error"]["Code"] in ("404", "NoSuchKey", "NotFound"):
            return None
        raise


def mirror(model: str, revision: str, bucket: str, *, api=None, download=hf_hub_download, s3=None) -> int:
    api = api or HfApi()
    s3 = s3 or boto3.client("s3")
    info = api.model_info(model, revision=revision, files_metadata=True)
    if info.sha != revision:
        print(f"Hugging Face resolved {revision} to {info.sha}: pin a full commit (scripts/pin-model.sh)")
        return 1
    files = [(f.rfilename, f.size) for f in info.siblings]
    prefix = f"hf/{model}/{revision}/"
    total = sum(size or 0 for _, size in files)
    print(f"{model}@{revision}: {len(files)} files, {total / 1e9:.2f} GB -> s3://{bucket}/{prefix}")

    copied = skipped = 0
    with tempfile.TemporaryDirectory() as tmp:
        for name, size in files:
            key = prefix + name
            if size is not None and s3_size(s3, bucket, key) == size:
                skipped += 1
                continue
            path = download(model, name, revision=revision, local_dir=tmp)
            s3.upload_file(path, bucket, key)
            os.remove(path)
            copied += 1
            print(f"  copied {name} ({(size or 0) / 1e9:.2f} GB)", flush=True)

    # Verify against Hugging Face's own list, not against what we just did.
    missing = [(n, sz) for n, sz in files if s3_size(s3, bucket, prefix + n) != sz]
    print(f"copied {copied}, already there {skipped}, wrong or missing {len(missing)}")
    for name, size in missing:
        print(f"  MISSING or wrong size: {name} (expected {size})")
    return 1 if missing else 0


if __name__ == "__main__":
    if len(sys.argv) != 4:
        sys.exit(__doc__)
    sys.exit(mirror(*sys.argv[1:4]))
