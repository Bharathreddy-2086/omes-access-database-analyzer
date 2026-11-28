"""Tenant-scoped report storage for local development or an EC2 IAM role."""
from __future__ import annotations

import mimetypes
import os
import tempfile
from pathlib import Path


REPORT_FILES = {"report.html", "inventory.json", "inventory.csv"}


class ReportStore:
    def __init__(self):
        self.backend = os.environ.get("OMES_REPORT_BACKEND", "local").lower()
        self.local_root = Path(os.environ.get(
            "OMES_REPORT_DIR", Path(os.environ.get(
                "OMES_DATA_DIR", Path(__file__).resolve().parents[1] / "output"
            )) / "reports"
        )).resolve()
        self.bucket = os.environ.get("OMES_REPORT_BUCKET")
        self.prefix = os.environ.get("OMES_REPORT_PREFIX", "omes-reports").strip("/")
        self.kms_key_arn = os.environ.get("OMES_REPORT_KMS_KEY_ARN")
        self._s3 = None
        production = os.environ.get("OMES_ENV", "development").lower() == "production"
        if production and self.backend != "s3":
            raise RuntimeError("OMES_REPORT_BACKEND=s3 is required in production")
        if self.backend == "s3":
            if not self.bucket:
                raise RuntimeError("OMES_REPORT_BUCKET is required when OMES_REPORT_BACKEND=s3")
            if production and not self.kms_key_arn:
                raise RuntimeError("OMES_REPORT_KMS_KEY_ARN is required in production")
            try:
                import boto3
            except ImportError as exc:
                raise RuntimeError("Install boto3 on the AWS report service") from exc
            self._s3 = boto3.client("s3")
        elif self.backend != "local":
            raise RuntimeError("OMES_REPORT_BACKEND must be 'local' or 's3'")

    @staticmethod
    def _safe_segment(value: str) -> str:
        if not value or any(char not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-" for char in value):
            raise ValueError("Invalid report identifier")
        return value

    def _key(self, user_id: str, job_id: str, filename: str) -> str:
        user_id = self._safe_segment(user_id)
        job_id = self._safe_segment(job_id)
        if filename not in REPORT_FILES:
            raise ValueError("Unknown report file")
        return f"{self.prefix}/{user_id}/{job_id}/{filename}"

    def save_job(self, user_id: str, job_id: str, output_dir: Path) -> None:
        for filename in REPORT_FILES:
            source = output_dir / filename
            if not source.is_file():
                continue
            key = self._key(user_id, job_id, filename)
            if self._s3:
                extra_args = {"ContentType": mimetypes.guess_type(filename)[0] or "application/octet-stream"}
                if self.kms_key_arn:
                    extra_args.update(ServerSideEncryption="aws:kms", SSEKMSKeyId=self.kms_key_arn)
                else:
                    extra_args["ServerSideEncryption"] = "AES256"
                self._s3.upload_file(
                    str(source), self.bucket, key,
                    ExtraArgs=extra_args,
                )
            else:
                destination = self.local_root / user_id / job_id / filename
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(source.read_bytes())

    def list_jobs(self, user_id: str) -> list[dict]:
        user_id = self._safe_segment(user_id)
        if self._s3:
            prefix = f"{self.prefix}/{user_id}/"
            paginator = self._s3.get_paginator("list_objects_v2")
            keys = [item["Key"] for page in paginator.paginate(Bucket=self.bucket, Prefix=prefix)
                    for item in page.get("Contents", [])]
            jobs = sorted({key[len(prefix):].split("/", 1)[0] for key in keys}, reverse=True)
            return [{"job_id": job, "files": [key.rsplit("/", 1)[-1] for key in keys
                     if f"/{job}/" in key]} for job in jobs]
        user_root = self.local_root / user_id
        if not user_root.is_dir():
            return []
        return [{"job_id": folder.name,
                 "files": sorted(path.name for path in folder.iterdir()
                                 if path.is_file() and path.name in REPORT_FILES)}
                for folder in sorted(user_root.iterdir(), reverse=True) if folder.is_dir()]

    def read(self, user_id: str, job_id: str, filename: str) -> bytes | None:
        key = self._key(user_id, job_id, filename)
        if self._s3:
            try:
                return self._s3.get_object(Bucket=self.bucket, Key=key)["Body"].read()
            except self._s3.exceptions.NoSuchKey:
                return None
        source = self.local_root / user_id / job_id / filename
        return source.read_bytes() if source.is_file() else None

    def check_ready(self) -> None:
        if self._s3:
            self._s3.head_bucket(Bucket=self.bucket)
            return
        self.local_root.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=self.local_root, prefix=".omes-ready-", delete=True):
            pass
