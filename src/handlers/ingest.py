"""Lambda entry point for the daily ingest. Thin adapter: wires AWS clients into IngestService."""

from __future__ import annotations

import logging
import os
from datetime import UTC, datetime

import boto3

from tally.config import Settings
from tally.ingest import IngestService, synced_today
from tally.repository import Repository
from tally.simplefin import SimpleFinClient

logging.getLogger().setLevel(os.environ.get("LOG_LEVEL", "INFO"))

_SETTINGS = Settings.from_env()
_ssm = boto3.client("ssm")
_s3 = boto3.client("s3")
_sns = boto3.client("sns")
_table = boto3.resource("dynamodb").Table(_SETTINGS.table_name)
_access_url: str | None = None  # cached for warm invocations; never logged


def _get_access_url() -> str:
    global _access_url
    if _access_url is None:
        resp = _ssm.get_parameter(Name=_SETTINGS.simplefin_param, WithDecryption=True)
        _access_url = resp["Parameter"]["Value"]
    return _access_url


class S3RawStore:
    def __init__(self, bucket: str):
        self.bucket = bucket

    def put(self, key: str, body: bytes) -> None:
        _s3.put_object(Bucket=self.bucket, Key=key, Body=body, ContentType="application/json")


class SnsNotifier:
    def __init__(self, topic_arn: str):
        self.topic_arn = topic_arn

    def publish(self, subject: str, body: str) -> None:
        _sns.publish(TopicArn=self.topic_arn, Subject=subject, Message=body)


def handler(event, context):
    if isinstance(event, dict) and event.get("catch_up"):
        state = Repository(_table).get_sync_state()
        if synced_today(state.last_success_ts, datetime.now(UTC), _SETTINGS.timezone):
            logging.info("catch-up run: today's sync already succeeded; nothing to do")
            return {"skipped": "already synced today"}
    try:
        service = IngestService(
            settings=_SETTINGS,
            provider=SimpleFinClient(_get_access_url()),
            repo=Repository(_table),
            raw_store=S3RawStore(_SETTINGS.raw_bucket),
            notifier=SnsNotifier(_SETTINGS.alert_topic_arn),
        )
        return service.run().as_dict()
    except Exception as exc:
        # Tell the human directly; the Errors alarm will also fire.
        try:
            SnsNotifier(_SETTINGS.alert_topic_arn).publish(
                "Tally: sync failed", f"The daily sync failed: {type(exc).__name__}: {exc}"[:2000]
            )
        finally:
            raise
