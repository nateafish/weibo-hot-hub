from __future__ import annotations

import argparse
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
from threading import Event, Lock
from typing import Any, Callable
from zoneinfo import ZoneInfo

from .ai_search import ai_client, fetch_ai_answer
from .hotlist import (
    HOTLIST_URL,
    PUBLIC_HOTLIST_URL,
    HotlistLoginError,
    fetch_hotlist,
    fetch_public_hotlist,
    hotlist_client,
    save_hotlist,
)
from .storage import (
    atomic_json,
    save_ai_answer,
    save_post_pages,
    save_topic_bundle,
)
from .topic import fetch_topic_bundle, fetch_topic_identity, topic_client
from .trend_watch import is_rate_limit_error
from .weibo import (
    ENGAGEMENT_FIELDS,
    LoginRequired,
    ParseError,
    ai_search_url,
    check_mobile_login,
    collect_mobile_search_pages,
    collect_search_pages,
    client,
    cookie_from_env,
    mobile_client,
    mobile_cookie_from_env,
    _sleep_with_jitter,
    retry_transient,
    unique_posts,
)


class HourlyValidationError(RuntimeError):
    pass


def _error(exc: Exception) -> str:
    return f"{type(exc).__name__}: {exc}"[:500]


def validate_report(report: dict[str, Any]) -> list[str]:
    """Return the list of degraded success rates; an empty list is healthy.

    The return value is informational: a degraded run still commits its raw
    hotlist and whatever enrichment succeeded, so metric anomalies can no
    longer cause a whole hour to disappear.
    """
    selected = int(report.get("selected_count") or 0)
    if selected <= 0:
        return ["hourly run selected no topics"]
    summary = report.get("summary") or {}
    rates = {
        "metrics": int(summary.get("metrics_saved") or 0) / selected,
        "posts": int(summary.get("posts_saved") or 0) / selected,
        "ai": sum(
            int(summary.get(key) or 0)
            for key in ("ai_saved", "ai_unchanged", "ai_refused")
        )
        / selected,
    }
    minimums = {"metrics": 0.7, "posts": 0.7, "ai": 0.5}
    if report.get("collection") == "enrichment":
        minimums = {"metrics": 1.0, "ai": 1.0}
    return [
        f"{name}={rates[name]:.0%}"
        for name, minimum in minimums.items()
        if rates[name] < minimum
    ]


def collect_post_pages(
    mobile_http: Any,
    pc_http: Any,
    topic: str,
    pages: int,
    use_mobile: bool,
) -> tuple[list[list[Any]], bool]:
    if use_mobile:
        try:
            return (
                collect_mobile_search_pages(
                    mobile_http,
                    topic,
                    pages=pages,
                    verify_login=False,
                ),
                True,
            )
        except ParseError as exc:
            if "403" not in str(exc):
                raise
    return collect_search_pages(pc_http, topic, pages=pages), False


def run_hourly(
    data_root: Path,
    pages: int = 1,
    max_topics: int = 0,
    *,
    started_at: datetime | None = None,
    pc_cookie: str | None = None,
    mobile_cookie: str | None = None,
    error_message: Callable[[Exception], str] = _error,
    allow_public_hotlist: bool = False,
    enrichment_only: bool = False,
    workers: int = 1,
) -> dict[str, Any]:
    if workers not in (1, 2) or (workers != 1 and not enrichment_only):
        raise ValueError("only enrichment collection supports two workers")
    beijing = ZoneInfo("Asia/Shanghai")
    if started_at is not None and started_at.utcoffset() is None:
        raise ValueError("started_at must include a time zone")
    started_at = started_at.astimezone(beijing) if started_at is not None else datetime.now(beijing)
    captured_at = started_at.replace(minute=0, second=0, microsecond=0)
    pc_cookie = cookie_from_env() if pc_cookie is None else pc_cookie
    if not enrichment_only and mobile_cookie is None:
        mobile_cookie = mobile_cookie_from_env()
    report: dict[str, Any] = {
        "collection": "enrichment" if enrichment_only else "full",
        "captured_at": captured_at.isoformat(),
        "started_at": started_at.isoformat(timespec="seconds"),
        "pages_per_topic": pages,
        "workers": workers,
        "topic_delay_seconds": {"base": 1.5, "jitter": 0.5},
        "topics": [],
    }

    hotlist_source = HOTLIST_URL
    try:
        with hotlist_client(pc_cookie) as pc_http:
            hot_topics = retry_transient(lambda: fetch_hotlist(pc_http))
    except HotlistLoginError as exc:
        if not allow_public_hotlist:
            raise
        hot_topics = retry_transient(fetch_public_hotlist)
        hotlist_source = PUBLIC_HOTLIST_URL
        report["pc_hotlist_error"] = str(exc)
    save_hotlist(data_root, captured_at, hot_topics, source_url=hotlist_source)
    report["hotlist_source"] = hotlist_source
    selected = hot_topics[:max_topics] if max_topics > 0 else hot_topics
    report["hotlist_count"] = len(hot_topics)
    report["selected_count"] = len(selected)

    with (
        topic_client() as public_http,
        (nullcontext() if enrichment_only else mobile_client(mobile_cookie)) as mobile_http,
        client(pc_cookie) as post_pc_http,
        ai_client(pc_cookie) as ai_http,
    ):
        if mobile_http is not None and not retry_transient(lambda: check_mobile_login(mobile_http)):
            raise LoginRequired("WEIBO_MOBILE_COOKIE failed /api/config login check")
        use_mobile_posts = True
        throttled = Event()
        topic_locks = {}
        lock_guard = Lock()

        def write_lock(topic_id: str):
            with lock_guard:
                return topic_locks.setdefault(topic_id, Lock())

        def collect_topic(job):
            nonlocal use_mobile_posts

            index, hot_topic = job
            if index and not throttled.is_set():
                _sleep_with_jitter(1.5, 0.5)
            if throttled.is_set():
                return None
            known_posts = []
            item: dict[str, Any] = {
                "rank": hot_topic.rank,
                "title": hot_topic.title,
                "query": hot_topic.query,
                "metrics": "pending",
                "posts": "windows" if enrichment_only else "pending",
                "ai": "pending",
            }
            try:
                bundle = retry_transient(lambda: fetch_topic_bundle(public_http, hot_topic.query, captured_at))
                item["topic_id"] = bundle.topic_id
                with write_lock(bundle.topic_id):
                    save_topic_bundle(data_root, bundle, captured_at, query=hot_topic.query)
                item["metrics"] = "saved"
            except Exception as exc:
                item["metrics"] = "failed"
                item["metrics_error"] = error_message(exc)
                if is_rate_limit_error(str(exc)):
                    # Stop hammering a throttled account; the raw hotlist is
                    # already saved and will still be committed this run.
                    item["circuit_breaker"] = "rate_limit"
                    throttled.set()
                    return item
                if enrichment_only and not item.get("topic_id"):
                    try:
                        item["topic_id"], _ = retry_transient(lambda: fetch_topic_identity(public_http, hot_topic.query))
                    except Exception as identity_error:
                        item["ai_error"] = error_message(identity_error)
                if not enrichment_only or not item.get("topic_id"):
                    return item

            if mobile_http is not None:
                try:
                    post_pages, use_mobile_posts = collect_post_pages(
                        mobile_http, post_pc_http, hot_topic.query, pages, use_mobile_posts,
                    )
                    save_post_pages(data_root, item["topic_id"], captured_at, post_pages)
                    known_posts = unique_posts(post_pages)
                    item["posts"] = "saved"
                    item["post_count"] = len(known_posts)
                except Exception as exc:
                    item["posts"] = "failed"
                    item["posts_error"] = error_message(exc)

            try:
                answer = retry_transient(lambda: fetch_ai_answer(ai_http, hot_topic.query))
                with write_lock(item["topic_id"]):
                    output = save_ai_answer(
                        data_root, item["topic_id"], datetime.now(captured_at.tzinfo).replace(microsecond=0),
                        answer, ai_search_url(hot_topic.query), reference_http=post_pc_http,
                        known_posts=known_posts, capture_hour=captured_at,
                    )
                item["ai"] = "refused" if answer.refused else ("saved" if output else "unchanged")
            except Exception as exc:
                item["ai"] = "failed"
                item["ai_error"] = error_message(exc)
                if is_rate_limit_error(str(exc)):
                    item["circuit_breaker"] = "rate_limit"
                    throttled.set()
            return item

        jobs = enumerate(selected)
        if workers == 1:
            report["topics"] = [item for item in map(collect_topic, jobs) if item is not None]
        else:
            with ThreadPoolExecutor(max_workers=workers) as executor:
                report["topics"] = [item for item in executor.map(collect_topic, jobs) if item is not None]

    report["summary"] = {
        "metrics_saved": sum(item["metrics"] == "saved" for item in report["topics"]),
        "posts_saved": sum(item["posts"] == "saved" for item in report["topics"]),
        "ai_saved": sum(item["ai"] == "saved" for item in report["topics"]),
        "ai_unchanged": sum(item["ai"] == "unchanged" for item in report["topics"]),
        "ai_refused": sum(item["ai"] == "refused" for item in report["topics"]),
    }
    if enrichment_only:
        counts = {"snapshots": 0, "posts": 0, "with_account": 0, **dict.fromkeys(ENGAGEMENT_FIELDS, 0)}
        for path in data_root.glob(f"topics/*/reference-index/{captured_at:%Y/%m/%d/%H}/*.json"):
            counts["snapshots"] += 1
            for post in json.loads(path.read_bytes())["posts"]:
                counts["posts"] += 1
                counts["with_account"] += bool(post.get("account"))
                for field in ENGAGEMENT_FIELDS:
                    counts[field] += post["engagement"].get(field) is not None
        report["references"] = counts
    issues = validate_report(report)
    report["status"] = "ok" if not issues else "degraded"
    report["finished_at"] = datetime.now(beijing).isoformat(timespec="seconds")
    report["validation"] = {
        "failed": issues,
        "rates": {
            "metrics": int(report["summary"]["metrics_saved"]) / len(selected),
            "posts": int(report["summary"]["posts_saved"]) / len(selected),
            "ai": sum(
                int(report["summary"].get(key) or 0)
                for key in ("ai_saved", "ai_unchanged", "ai_refused")
            )
            / len(selected),
        },
    }
    report_path = (
        data_root
        / "runs"
        / captured_at.strftime("%Y")
        / captured_at.strftime("%m")
        / captured_at.strftime("%d")
        / f"{captured_at:%H}.json"
    )
    atomic_json(report_path, report)
    return report


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-root", type=Path, default=Path("data"))
    parser.add_argument("--pages", type=int, default=1)
    parser.add_argument("--max-topics", type=int, default=0)
    parser.add_argument("--github-output", type=Path)
    parser.add_argument("--allow-public-hotlist", action="store_true")
    parser.add_argument("--expected-hour")
    parser.add_argument("--enrichment-only", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.pages <= 10:
        parser.error("--pages must be between 1 and 10")
    if args.max_topics < 0:
        parser.error("--max-topics cannot be negative")
    started_at = datetime.now(ZoneInfo("Asia/Shanghai"))
    if args.expected_hour and args.expected_hour != started_at.strftime("%Y/%m/%d/%H"):
        print("The cloud fallback window ended before collection started.")
        return
    report = run_hourly(
        args.data_root, args.pages, args.max_topics, started_at=started_at,
        allow_public_hotlist=args.allow_public_hotlist,
        enrichment_only=args.enrichment_only,
    )
    if args.github_output:
        captured_at = datetime.fromisoformat(report["captured_at"])
        with args.github_output.open("a", encoding="utf-8") as output:
            output.write(f"hour={captured_at:%Y/%m/%d/%H}\n")
    print(report["summary"])
    print("hotlist source: " + report["hotlist_source"])
    if "references" in report:
        print("reference coverage: " + json.dumps(report["references"]))
    if report["validation"]["failed"]:
        print("validation degraded: " + ", ".join(report["validation"]["failed"]))


if __name__ == "__main__":
    main()
