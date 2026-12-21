#!/usr/bin/env python3
"""Discover public WeChat links without a login, or verify a Pages deployment."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
import html
import json
import os
from pathlib import Path
import re
from threading import Event
import time
from urllib.parse import parse_qs, urlparse

import requests

try:
    from scripts.wechat_sources import canonical_url, targets, identity
    from scripts.wechat_http import retry, TemporaryFailure
except ModuleNotFoundError:
    from wechat_sources import canonical_url, targets, identity
    from wechat_http import retry, TemporaryFailure

SEARCH_URL = "https://mcp.exa.ai/mcp"
RECENT_SEARCH_URL = SEARCH_URL + '?tools=web_search_advanced_exa'
SITE_URL = "https://wanyingyu7-dotcom111.github.io/ai-perspective/"
URL_PATTERN = re.compile(r'https?://mp\.weixin\.qq\.com/s(?:/[A-Za-z0-9_-]+|\?[^\s<>"\\]+)')


def rpc_result(text):
    """Read JSON or complete SSE events, including multiline data events."""
    messages = []
    if text.lstrip().startswith("{"):
        messages.append(json.loads(text))
    else:
        for event in re.split(r"\r?\n\r?\n", text.strip()):
            data = [line[5:].lstrip(" ") for line in event.splitlines() if line.startswith("data:")]
            if data:
                messages.append(json.loads("\n".join(data)))
    for message in messages:
        if message.get("error"):
            detail = json.dumps(message['error']).lower()
            if re.search(r'429|rate.?limit|too many requests', detail):
                raise TemporaryFailure('search_rate_limited')
            raise ValueError("search_rpc_error")
        result = message.get("result")
        if isinstance(result, dict):
            if result.get("isError"):
                if re.search(r'429|rate.?limit|too many requests', json.dumps(result).lower()):
                    raise TemporaryFailure('search_rate_limited')
                raise ValueError("search_provider_error")
            content = result.get("content")
            if not isinstance(content, list):
                raise ValueError("search_invalid_content")
            return "\n".join(c["text"] for c in content if c.get("type") == "text" and isinstance(c.get("text"), str))
    raise ValueError("search_missing_result")


def search_articles(account, now, *, broad=False, post=requests.post):
    month = "" if broad else now.strftime("%Y年%m月")
    query = f'{account} {month} 发布 更新 官方公众号 site:mp.weixin.qq.com/s/'
    arguments = {"query": query, "numResults": 5,
        "objective": f"寻找{account}官方微信公众号公开文章原文链接，优先最近30天发布或产品更新。排除媒体转载。返回原文链接；账号和日期将另行核验，不能推断或编造。"}
    if not broad:
        arguments = {'query': f'"{account}" 发布 更新', 'numResults': 5,
                     'includeDomains': ['mp.weixin.qq.com'], 'startPublishedDate': (now - timedelta(days=30)).date().isoformat(),
                     'endPublishedDate': (now + timedelta(days=1)).date().isoformat(), 'textMaxCharacters': 2000}
    def request():
        response = post(SEARCH_URL if broad else RECENT_SEARCH_URL, headers={"Accept": "application/json, text/event-stream",
        "Content-Type": "application/json"}, json={"jsonrpc": "2.0", "id": 1,
        "method": "tools/call", "params": {"name": "web_search_exa" if broad else 'web_search_advanced_exa', 'arguments': arguments}}, timeout=(5, 25))
        response.raise_for_status()
        response.encoding = "utf-8"
        return rpc_result(response.text)
    content = retry(request, attempts=2)
    urls = []
    known = next((record for company in targets() if (record := identity(company, account))), None)
    for match in URL_PATTERN.finditer(content):
        try:
            url = canonical_url(html.unescape(match[0]))
        except ValueError:
            continue
        account_id = parse_qs(urlparse(url).query).get('__biz', [None])[0]
        if known and account_id and account_id != known['account_id']:
            continue
        if url not in urls:
            urls.append(url)
    return urls[:5]


def discover(now, *, search=search_articles, companies=None):
    companies = targets() if companies is None else companies
    jobs = [(company, account) for company, names in companies.items() for account in names]
    unavailable = Event()
    def one(job):
        company, account = job
        if unavailable.is_set():
            return {"account_name": account, "ok": False, "error": "search_backend_unavailable"}, []
        try:
            if search is search_articles:
                time.sleep(1.1)
            urls = search(account, now)
            if not urls:
                urls = search(account, now, broad=True)
            known = identity(company, account)
            return {"account_name": account, "ok": True}, [
                {"company_id": company, "account_name": known['account_name'] if known else account, "url": url} for url in dict.fromkeys(urls[:10])]
        except (ValueError, requests.RequestException) as exc:
            # Never persist provider text, headers, cookies, or full article bodies.
            code = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            if isinstance(exc, requests.HTTPError) and exc.response is not None:
                code = f"search_http_{exc.response.status_code}"
                if exc.response.status_code in {401, 403, 429}:
                    unavailable.set()
            if code in {"search_provider_error", "search_rpc_error", 'search_rate_limited'}:
                unavailable.set()
            return {"account_name": account, "ok": False, "error": code}, []
    with ThreadPoolExecutor(max_workers=1) as pool:
        checked = list(pool.map(one, jobs))
    return {"searches": [s for s, _ in checked], "candidates": [c for _, rows in checked for c in rows]}


AIHOT_HOME = "https://aihot.news/"
AIHOT_STOP = {"aihot_http_429", "aihot_http_566", "aihot_http_567", "aihot_cooldown"}


def aihot_web(get, now):
    """Cross-check both public lists with their official feeds. No article fetches."""
    from bs4 import BeautifulSoup
    from email.utils import parsedate_to_datetime
    from urllib.parse import urlparse
    from xml.etree import ElementTree as ET

    stats, cards, rows = {}, {}, {}
    for mode, page, feed in (("selected", "", "feed.xml"), ("all", "all", "feed/all.xml")):
        info = stats[mode] = {"cards": 0, "rss": 0}
        for kind, path in (("page", page), ("feed", feed)):
            try:
                response = get(AIHOT_HOME + path, timeout=(4, 10), headers={
                    "User-Agent": "AI-News-Radar/0.8 aihot-api/2.0.0", "Accept-Encoding": "gzip"})
                if response.status_code in (429, 566, 567):
                    stats["stop"] = f"aihot_http_{response.status_code}"
                    return list(rows.values()), stats
                response.raise_for_status()
                body = response.content
                if not isinstance(body, bytes):
                    raise ValueError("invalid response")
                if kind == "page":
                    soup = BeautifulSoup(body.decode("utf-8"), "html.parser")
                    for card in soup.select("article[data-item-id]"):
                        uid = card["data-item-id"]
                        if not re.fullmatch(r"[a-zA-Z0-9_-]+", uid):
                            continue
                        badge = card.select_one('[title^="AI 评分"]')
                        score = re.search(r"(\d+)/100", badge["title"]) if badge else None
                        cards.setdefault(uid, (mode, int(score[1]) if score else None))
                        info["cards"] += 1
                    if not info["cards"]:
                        raise ValueError("no cards")
                    continue
                for entry in ET.fromstring(body).findall("./channel/item"):
                    uid = (entry.findtext("guid") or "").strip()
                    title = (entry.findtext("title") or "").strip()
                    if not uid or not title or entry.findtext("link") != AIHOT_HOME + "items/" + uid:
                        continue
                    try:
                        stamp = parsedate_to_datetime(entry.findtext("pubDate") or "")
                        content = BeautifulSoup(entry.findtext("description") or "", "html.parser")
                        href = next((a["href"] for a in content.select("a[href]")
                                     if a.get_text(strip=True) == "阅读原文"), "")
                        parsed = urlparse(href)
                        if (not stamp.tzinfo or not now - timedelta(days=7) <= stamp <= now
                                or parsed.scheme not in ("http", "https") or not parsed.hostname
                                or parsed.hostname == "aihot.news" or parsed.username is not None):
                            continue
                    except (TypeError, ValueError, OverflowError):
                        continue
                    author = re.fullmatch(r"noreply@aihot\.news \((.+)\)", entry.findtext("author") or "")
                    info["rss"] += 1
                    card_mode, score = cards.get(uid, (mode, None))
                    rows.setdefault(href, dict(id=uid, title=title, publishedAt=stamp.isoformat(),
                        source={"name": author[1] if author else "AI HOT"}, links={"original": href},
                        selected=mode == "selected" or card_mode == "selected", score=score,
                        summary=content.p.get_text(" ", strip=True) if content.p else None,
                        web_feed=AIHOT_HOME + feed))
                if not info["rss"]:
                    raise ValueError("no dated originals")
            except (requests.RequestException, ValueError, ET.ParseError) as exc:
                code = getattr(getattr(exc, "response", None), "status_code", None)
                info[kind + "_error"] = f"http_{code}" if code else type(exc).__name__
    stats["unique"] = len(rows)
    unmatched = sorted(set(cards) - {r["id"] for r in rows.values()})
    stats["unmatched_cards"] = len(unmatched)
    stats["pending_links"] = [AIHOT_HOME + "items/" + uid for uid in unmatched[:10]]
    return list(rows.values()), stats


def add_aihot_leads(items, companies, candidates, seen, counts):
    for item in items:
        if not isinstance(item, dict):
            continue
        source = item.get("source")
        name = source.get("name", "") if isinstance(source, dict) else ""
        if not isinstance(name, str) or not name.startswith("公众号："):
            continue
        name = name.removeprefix("公众号：").strip()
        # Parentheses in the aggregator label are descriptions, never
        # proof of account ownership. Reject merely matching prefixes.
        possible = [(company, account) for company, accounts in companies.items() for account in accounts
                    if name == account or name.startswith(account + "（") or name.startswith(account + " (")]
        if not possible:
            continue
        company, account = max(possible, key=lambda row: len(row[1]))
        links = item.get("links") if isinstance(item.get("links"), dict) else {}
        try:
            url = canonical_url(links.get("original"))
        except ValueError:
            continue
        key = (company, account, url)
        if key in seen:
            continue
        seen.add(key)
        counts[account] = counts.get(account, 0) + 1
        candidates.append({"company_id": company, "account_name": account, "url": url})


def aihot_candidates(now, *, companies=None, get=requests.get, max_pages=65, query=None, sleep=time.sleep):
    """Discover URLs only; publisher identity and dates still require original-page verification."""
    companies = targets() if companies is None else companies
    candidates, seen, counts = [], set(), {}
    cursor, pages, more = None, 0, True
    retries_left = 2

    def backoff(seconds):
        nonlocal retries_left
        retries_left -= 1
        sleep(seconds)

    try:
        while more and pages < max_pages:
            params = {"mode": "all", "window": "7d", "by": "published", "limit": 100}
            if query:
                params['q'] = query
            if cursor:
                params["cursor"] = cursor
            def fetch_page():
                response = get("https://aihot.news/api/v1/items", params=params,
                    headers={"User-Agent": "AI-News-Radar/0.8 aihot-api/2.0.0"}, timeout=(5, 25))
                response.raise_for_status()
                return response

            # Two extra attempts per query, shared across pages.
            data = retry(fetch_page, attempts=1 + retries_left, sleep=backoff,
                         extra_statuses=(522, 524)).json()
            if data.get("schemaVersion") != 1 or not isinstance(data.get("items"), list) or not isinstance(data.get("page"), dict):
                raise ValueError("aihot_invalid_response")
            pages += 1
            add_aihot_leads(data["items"], companies, candidates, seen, counts)
            page = data["page"]
            more = bool(page.get("hasMore"))
            next_cursor = page.get("nextCursor")
            if more and (not isinstance(next_cursor, str) or not next_cursor or next_cursor == cursor):
                raise ValueError("aihot_invalid_cursor")
            cursor = next_cursor
        return {"ok": not more, "pages": pages, "truncated": more, "candidates": candidates}
    except (ValueError, requests.RequestException) as exc:
        return {"ok": False, "pages": pages, "truncated": more, "candidates": candidates,
                "error": (f"aihot_http_{exc.response.status_code}"
                          if isinstance(exc, requests.HTTPError) and exc.response is not None
                          else str(exc) if isinstance(exc, ValueError) else type(exc).__name__)}


def verify_publication(snapshot, *, timeout=300, get=requests.get, clock=time.monotonic, sleep=time.sleep):
    expected = snapshot["last_run"]["at"]
    deadline = clock() + timeout
    while clock() < deadline:
        try:
            response = get(SITE_URL + "data/source-status.json", params={"verify": time.time_ns()}, timeout=(5, 15))
            response.raise_for_status()
            status = next((s for s in response.json().get("sites", []) if s.get("site_id") == "wechat_bridge"), None)
            if status and status.get("discovery", {}).get("at") == expected:
                # Header check avoids downloading the entire reader just to check availability.
                with get(SITE_URL, stream=True, timeout=(5, 15)) as page:
                    page.raise_for_status()
                return status
        except (requests.RequestException, ValueError):
            pass
        sleep(10)
    raise ValueError("pages_snapshot_verification_timeout")


def collection_state(run, discovery):
    supplemental = discovery.get('supplemental_discovery', {})
    if (run['searched_accounts'] == 0 and not supplemental.get('ok')) or (
            run['candidates'] > 0 and run['verified'] == 0 and run.get('errors')):
        return 'failed'
    return 'partial' if run.get('errors') or supplemental.get('ok') is False or any(
        p.get('ok') is False for p in supplemental.get('pilot_queries', [])) else 'complete'


def local_leads(raw):
    # Workflow input is untrusted. Accept short public article IDs only.
    allowed = {a: c for c, group in targets().items() for a in group}
    data = json.loads(raw or '{}')
    if not isinstance(data, dict):
        raise ValueError('invalid_local_batch')
    rows = []
    for account, ids in data.items():
        if account not in allowed or not isinstance(ids, list):
            raise ValueError('invalid_local_account')
        for token in ids:
            if not isinstance(token, str) or not re.fullmatch(r'[a-zA-Z0-9_-]{6,100}', token) or len(rows) >= 500:
                raise ValueError('invalid_local_article')
            rows.append(dict(company_id=allowed[account], account_name=account,
                             url='https://mp.weixin.qq.com/s/' + token))
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--verify-deployment", type=Path)
    args = parser.parse_args()
    try:
        if args.verify_deployment:
            status = verify_publication(json.loads(args.verify_deployment.read_text(encoding="utf-8")))
            print(json.dumps({"deployed": True, "snapshot_at": status["discovery"]["at"],
                              "item_count": status["item_count"], "collection_ok": status["ok"]}))
            return 0
        if not args.output:
            parser.error("--output or --verify-deployment is required")
        now = datetime.now(timezone.utc)
        api_results = [aihot_candidates(now)]
        for q in ('千问', '通义'):
            if api_results[-1].get('error') in {'aihot_http_429', 'aihot_http_566', 'aihot_http_567'}:
                break
            api_results.append(aihot_candidates(now, companies={'qwen': targets()['qwen']}, max_pages=3, query=q))
        supplemental = api_results[0]
        errors = {result.get("error") for result in api_results}
        if any(errors) and not errors.intersection(AIHOT_STOP):
            web, supplemental["web"] = aihot_web(requests.get, now)
            add_aihot_leads(web, targets(), supplemental["candidates"], set(), {})
        local = local_leads(os.environ.get('WECHAT_LOCAL_IDS'))
        supplemental['local_count'] = len(local)
        supplemental['candidates'] = local + [row for result in api_results[1:] for row in result['candidates']] + supplemental['candidates']
        supplemental['pilot_queries'] = [{k: v for k, v in result.items() if k != 'candidates'} for result in api_results[1:]]
        payload = discover(now)
        # Timestamped recent API leads get the budget before broad historical search.
        counts, seen, combined = {}, set(), []
        priority = supplemental["candidates"]
        for i, row in enumerate(priority + payload["candidates"]):
            key = (row["company_id"], row["account_name"], row["url"])
            account = row["account_name"]
            if key not in seen and (i < len(priority) or counts.get(account, 0) < 10):
                seen.add(key)
                counts[account] = counts.get(account, 0) + 1
                combined.append(row)
        payload["candidates"] = combined
        payload["supplemental_discovery"] = {k: v for k, v in supplemental.items() if k != "candidates"}
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        failed = sum(not s["ok"] for s in payload["searches"])
        print(json.dumps({"target_accounts": len(payload["searches"]), "searched_accounts": len(payload["searches"]) - failed, "failed_searches": failed,
                          "candidates": len(payload["candidates"]), "supplemental_discovery": payload["supplemental_discovery"],
                          'search_errors': [s for s in payload['searches'] if not s['ok']]}))
        return 2 if failed or not supplemental["ok"] or any(not p['ok'] for p in supplemental['pilot_queries']) else 0
    except (OSError, ValueError, requests.RequestException) as exc:
        print(json.dumps({"error": str(exc) if isinstance(exc, ValueError) else type(exc).__name__}))
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
