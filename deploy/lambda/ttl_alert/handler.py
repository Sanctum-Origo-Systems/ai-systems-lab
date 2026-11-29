"""Lambda that reports lab resources whose `ttl` tag has expired, is missing or is malformed.

Single file, standard library plus boto3 only, so it can be packaged without labkit.
It only reads tags and publishes one SNS message; it never deletes, stops or modifies anything.
"""

import os
import re
from collections.abc import Callable
from datetime import UTC, date, datetime

import boto3

TOPIC_ENV = "LAB_TTL_ALERT_TOPIC_ARN"
PROJECT_TAG_ENV = "LAB_TTL_ALERT_PROJECT_TAG"
DEFAULT_PROJECT_TAG = "ai-systems-lab"
SUBJECT = "ai-systems-lab: resources past or missing ttl"
TTL_NONE = "none"
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

Entry = tuple[str, str | None, str]


def _parse_ttl(value: str) -> date | None:
    if not _DATE_RE.match(value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _project_tag_filter() -> list[dict]:
    project = os.environ.get(PROJECT_TAG_ENV, "") or DEFAULT_PROJECT_TAG
    return [{"Key": "project", "Values": [project]}]


def find_expired(tagging_client, today: date) -> list[Entry]:
    """Return sorted (ARN, ttl value, reason) entries for resources that need attention.

    Only resources whose `project` tag equals LAB_TTL_ALERT_PROJECT_TAG (default
    ai-systems-lab) are scanned.
    """
    entries: list[Entry] = []
    token = ""
    tag_filter = _project_tag_filter()
    while True:
        kwargs = {"TagFilters": tag_filter}
        if token:
            kwargs["PaginationToken"] = token
        page = tagging_client.get_resources(**kwargs)
        for resource in page.get("ResourceTagMappingList", []):
            arn = resource["ResourceARN"]
            tags = {t["Key"]: t["Value"] for t in resource.get("Tags", [])}
            if "ttl" not in tags:
                entries.append((arn, None, "missing"))
                continue
            ttl = tags["ttl"]
            if ttl == TTL_NONE:
                continue
            parsed = _parse_ttl(ttl)
            if parsed is None:
                entries.append((arn, ttl, "malformed"))
            elif parsed < today:
                entries.append((arn, ttl, "expired"))
        token = page.get("PaginationToken", "")
        if not token:
            break
    return sorted(entries, key=lambda e: (e[0], e[1] or "", e[2]))


def _topic_arn() -> str:
    topic = os.environ.get(TOPIC_ENV, "")
    if not topic:
        raise RuntimeError(f"{TOPIC_ENV} is not set")
    return topic


def format_message(entries: list[Entry]) -> str:
    return "\n".join(
        f"{arn} ttl={ttl if ttl is not None else '-'} reason={reason}"
        for arn, ttl, reason in entries
    )


def check(tagging_client, sns_client, clock: Callable[[], datetime]) -> dict:
    """Core: find reported resources and publish one SNS alert if there are any."""
    topic = _topic_arn()
    entries = find_expired(tagging_client, clock().date())
    if entries:
        sns_client.publish(TopicArn=topic, Subject=SUBJECT, Message=format_message(entries))
    return {"reported": len(entries)}


def handler(event, context) -> dict:
    _topic_arn()
    return check(
        boto3.client("resourcegroupstaggingapi"),
        boto3.client("sns"),
        lambda: datetime.now(UTC),
    )
