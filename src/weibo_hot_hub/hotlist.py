from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from .storage import atomic_json
from .weibo import LoginRequired, cookie_from_env, search_url


HOTLIST_URL = "https://s.weibo.com/top/summary"
PUBLIC_HOTLIST_URL = "https://weibo.com/ajax/side/hotSearch"
LOGIN_FLAG = re.compile(r"""['"](?:islogin|isLogin)['"]\]?\s*[:=]\s*['"]?([01])\b""")


class HotlistLoginError(LoginRequired):
    pass


@dataclass(frozen=True)
class HotTopic:
    rank: int
    title: str
    query: str
    url: str
    heat: int | None
    label: str | None


def hotlist_client(cookie: str) -> httpx.Client:
    return httpx.Client(
        headers={
            "Cookie": cookie,
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/126.0.0.0 Safari/537.36"
            ),
            "Referer": "https://weibo.com/",
            "Accept-Language": "zh-CN,zh;q=0.9",
        },
        timeout=30,
        follow_redirects=True,
    )


def parse_hotlist(source: str) -> list[HotTopic]:
    soup = BeautifulSoup(source, "html.parser")
    result: list[HotTopic] = []
    seen: set[str] = set()
    for row in soup.select("table tbody tr"):
        anchor = row.select_one('td.td-02 a[href*="/weibo?q="]')
        if anchor is None:
            continue
        title = anchor.get_text(" ", strip=True)
        href = str(anchor.get("href") or "")
        if not title or title in seen:
            continue
        seen.add(title)
        query = (parse_qs(urlparse(href).query).get("q") or [f"#{title}#"])[0]
        rank_node = row.select_one("td.td-01")
        rank_text = rank_node.get_text(strip=True) if rank_node else ""
        rank = int(rank_text) if rank_text.isdigit() else len(result) + 1
        heat_node = row.select_one("td.td-02 span")
        heat_text = heat_node.get_text(strip=True) if heat_node else ""
        heat = int(heat_text) if heat_text.isdigit() else None
        label_node = row.select_one("td.td-03")
        label = label_node.get_text(" ", strip=True) if label_node else None
        result.append(
            HotTopic(
                rank=rank,
                title=title,
                query=query,
                url=urljoin("https://s.weibo.com", href),
                heat=heat,
                label=label or None,
            )
        )
    if not result:
        raise LoginRequired("No hot topics found; Cookie may be invalid or page changed")
    return result


def fetch_hotlist(http: httpx.Client) -> list[HotTopic]:
    response = http.get(HOTLIST_URL)
    response.raise_for_status()
    if "passport.weibo.com" in str(response.url) or "/visitor/" in str(response.url):
        raise HotlistLoginError("pc_hotlist_redirected_to_login")
    login_flag = LOGIN_FLAG.search(response.text)
    if login_flag and login_flag.group(1) == "0":
        raise HotlistLoginError("pc_hotlist_reports_logged_out")
    try:
        return parse_hotlist(response.text)
    except LoginRequired:
        reason = "pc_logged_in_hotlist_rows_missing" if login_flag else "pc_hotlist_no_rows_or_login_marker"
        raise HotlistLoginError(reason) from None


def parse_public_hotlist(payload: Any) -> list[HotTopic]:
    if not isinstance(payload, dict) or payload.get("ok") != 1:
        raise HotlistLoginError("public_hotlist_unavailable")
    data = payload.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("realtime"), list):
        raise HotlistLoginError("public_hotlist_invalid")
    ranked = [
        row for row in data["realtime"] if isinstance(row, dict)
        and type(row.get("realpos")) is int and row["realpos"] > 0
    ]
    rows = [(row["realpos"], row) for row in sorted(ranked, key=lambda row: row["realpos"])]
    pinned = data.get("hotgov")
    if isinstance(pinned, dict):
        rows.insert(0, (1, pinned))
    topics = []
    seen = set()
    for rank, row in rows:
        word = row.get("word")
        if not isinstance(word, str) or not word.strip("# "):
            continue
        title = word.strip("# ")
        if title in seen:
            continue
        seen.add(title)
        scheme = row.get("word_scheme")
        query = scheme if isinstance(scheme, str) and scheme else f"#{title}#"
        heat = row.get("num")
        label = row.get("label_name")
        topics.append(HotTopic(rank, title, query, search_url(query, 1),
                               heat if type(heat) is int else None,
                               label if isinstance(label, str) and label else None))
    if not topics:
        raise HotlistLoginError("public_hotlist_empty")
    return topics


def fetch_public_hotlist() -> list[HotTopic]:
    response = httpx.get(
        PUBLIC_HOTLIST_URL,
        headers={"Referer": "https://weibo.com/", "Accept": "application/json"},
        timeout=30,
    )
    response.raise_for_status()
    try:
        return parse_public_hotlist(response.json())
    except ValueError:
        raise HotlistLoginError("public_hotlist_non_json") from None


def save_hotlist(
    root: Path, captured_at: datetime, topics: list[HotTopic], *, source_url: str = HOTLIST_URL
) -> Path:
    path = (
        root
        / "hotlists"
        / captured_at.strftime("%Y")
        / captured_at.strftime("%m")
        / captured_at.strftime("%d")
        / f"{captured_at:%H}.json"
    )
    atomic_json(
        path,
        {
            "captured_at": captured_at.isoformat(),
            "source_url": source_url,
            "count": len(topics),
            "topics": [asdict(topic) for topic in topics],
        },
    )
    return path

