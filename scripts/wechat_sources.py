#!/usr/bin/env python3
"""Verify agent-discovered public WeChat URLs; keep credentials and search off-repo."""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import html
import json
from pathlib import Path
import re
import tempfile
from urllib.parse import parse_qs, urlencode, urlparse
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup
try:
    from scripts.wechat_http import retry
except ModuleNotFoundError:
    from wechat_http import retry

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "config/wechat_sources.json"
DEFAULT_OUTPUT = ROOT / "data/bridge/wechat-accounts.json"
SCHEMA = "wechat_accounts_v1"
UTC = timezone.utc
SHANGHAI = ZoneInfo("Asia/Shanghai")
MOBILE_UA = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148"


def targets():
    return json.loads(CONFIG.read_text(encoding="utf-8"))["companies"]


def identity(company, name):
    for record in json.loads(CONFIG.read_text(encoding='utf-8')).get('identities', []):
        if record['company_id'] == company and name in record['search_terms']:
            return record
    return None


def normalized_name(value):
    # Spacing/case are cosmetic. Do not fuzzy-match other accounts or media reprints.
    return re.sub(r"\s+", "", str(value or "")).casefold()


def retained_account_rows(rows, now):
    """Keep the latest 20 and every valid seven-day row for weekend catch-up."""
    rows = sorted(rows, key=lambda r: (r.get('published') or '', r['verified_at']), reverse=True)
    recent = sum(bool(published_datetime(r.get('published'))) and
                 now - timedelta(days=7) <= published_datetime(r['published']) <= now for r in rows)
    return rows[:max(20, recent)]


def canonical_url(value):
    parsed = urlparse(str(value or ""))
    if parsed.scheme not in {"http", "https"} or parsed.netloc != "mp.weixin.qq.com":
        raise ValueError("not_a_public_wechat_article")
    if re.fullmatch(r"/s/[A-Za-z0-9_-]+", parsed.path):
        return "https://mp.weixin.qq.com" + parsed.path
    if parsed.path == "/s":
        query = parse_qs(parsed.query)
        keys = ("__biz", "mid", "idx", "sn")
        if all(query.get(key) for key in keys):
            return "https://mp.weixin.qq.com/s?" + urlencode({key: query[key][0] for key in keys})
    raise ValueError("not_a_public_wechat_article")


def iso(value):
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def canonical_evidence_url(value, article_url):
    """Accept public article evidence, never authenticated API/RSS addresses."""
    url = canonical_url(article_url)
    parsed = urlparse(str(value or ""))
    if parsed.netloc == "weread.qq.com":
        query = parse_qs(parsed.query, keep_blank_values=True)
        if (parsed.scheme != "https" or parsed.path != "/web/mp/content"
                or parsed.fragment or set(query) != {"reviewId"}
                or len(query["reviewId"]) != 1):
            raise ValueError("invalid_weread_evidence")
        review = query["reviewId"][0]
        match = re.fullmatch(r"MP_WXS_\d+_([A-Za-z0-9_~\-]+)", review)
        if not match or canonical_url("https://mp.weixin.qq.com/s/" + match[1].replace("~", "_")) != url:
            raise ValueError("evidence_article_mismatch")
        return "https://weread.qq.com/web/mp/content?" + urlencode({"reviewId": review})
    archived = re.fullmatch(r"(https://web\.archive\.org/web/\d+(?:id_)?/)(https://mp\.weixin\.qq\.com/.*)", str(value or ""))
    target = canonical_url(archived[2] if archived else value)
    if target != url:
        raise ValueError("evidence_article_mismatch")
    return (archived[1] if archived else "") + target


def published_datetime(value):
    """Require an absolute, complete date; date-only means Shanghai midnight."""
    if not value:
        return None
    text = str(value).strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?", text):
        return None
    try:
        result = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return (result if result.tzinfo else result.replace(tzinfo=SHANGHAI)).astimezone(UTC)
    except ValueError:
        return None


def js_value(source, name):
    pattern = rf"\b{re.escape(name)}\s*[:=]\s*(['\"])((?:\\.|(?!\1).)*?)\1"
    match = re.search(pattern, source, re.S)
    if not match:
        return None
    value = match[2]
    value = re.sub(r"\\x([0-9a-fA-F]{2})", lambda m: chr(int(m[1], 16)), value)
    value = re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m[1], 16)), value)
    return html.unescape(value.replace("\\'", "'").replace('\\"', '"').replace("\\/", "/"))


def parse_article(source, requested_account, url, now, *, publisher=None):
    soup = BeautifulSoup(source, "html.parser")
    if "当前环境异常" in soup.get_text(strip=True) and not soup.select_one("#activity-name"):
        raise ValueError("wechat_verification_required")
    nickname = soup.select_one("#js_name") or soup.select_one(".rich_media_meta_nickname")
    account = nickname.get_text(" ", strip=True) if nickname else js_value(source, "nick_name")
    title_node = soup.select_one("#activity-name, .rich_media_title")
    title = title_node.get_text(" ", strip=True) if title_node else None
    og = soup.select_one('meta[property="og:title"]')
    title = title or (og.get("content") if og else None) or js_value(source, "msg_title")
    if not account or not title:
        raise ValueError("blocked_or_missing_article_metadata")
    # A link parameter or an embedded reprint cannot authenticate a different byline.
    match = re.search(r"""(?m)^\s*(?:window\.biz|var\s+biz)\s*=\s*(?:['"]{2}\s*\|\|\s*)?['"]([A-Za-z0-9+/]+={0,2})['"]""", source)
    page_id = match[1] if match else None
    renamed = normalized_name(account) != normalized_name(requested_account)
    if renamed:
        if not publisher or account not in publisher.get('publisher_names', []):
            raise ValueError("account_mismatch")
        if not page_id or page_id != publisher['account_id']:
            raise ValueError("account_id_mismatch")
    date_node = soup.select_one("#publish_time, #post-date")
    published = published_datetime(date_node.get_text(strip=True) if date_node else None)
    if not published:
        published = published_datetime(js_value(source, "publish_time") or js_value(source, "create_time"))
    if not published:
        # ct is the original publication time, never an archive capture timestamp.
        ct = js_value(source, "ct")
        if not ct:
            match = re.search(r"\bct\s*[:=]\s*(\d{10})(?!\d)", source)
            ct = match[1] if match else None
        if ct and re.fullmatch(r"\d{10}", ct):
            published = datetime.fromtimestamp(int(ct), UTC)
    if published and published > now:
        raise ValueError("future_publication_date")
    row = {"url": canonical_url(url), "title": title, "account_name": account,
            "published": iso(published) if published else None,
            "verified_at": iso(now), "account_verified": True}
    if renamed:
        row.update(account_name=publisher['account_name'], published_as=account)
    account_id = page_id or js_value(source, 'biz') or parse_qs(urlparse(url).query).get('__biz', [None])[0]
    if account_id and re.fullmatch(r'[A-Za-z0-9+/]+={0,2}', account_id):
        row['account_id'] = account_id
    return row


def read_page(url):
    # Only follow redirects within the requested public host. Never use a login session.
    host = urlparse(url).netloc
    for _ in range(5):
        def request():
            r = requests.get(url, headers={"User-Agent": MOBILE_UA}, timeout=20, allow_redirects=False)
            r.raise_for_status()
            return r
        response = retry(request)
        if response.is_redirect:
            from urllib.parse import urljoin
            redirected = urljoin(url, response.headers["Location"])
            if urlparse(redirected).netloc != host or urlparse(redirected).scheme != "https":
                raise ValueError("redirect_outside_public_source")
            url = redirected
            continue
        response.raise_for_status()
        response.encoding = "utf-8"
        return response.text
    raise ValueError("too_many_redirects")


def verify_candidate(candidate, now):
    company = candidate.get("company_id")
    account = candidate.get("account_name")
    if company not in targets() or account not in targets()[company]:
        raise ValueError("unknown_target_account")
    url = canonical_url(candidate.get("url"))
    def parse(source):
        try:
            return parse_article(source, account, url, now, publisher=identity(company, account))
        except ValueError as exc:
            if str(exc) != 'account_mismatch':
                raise
            # An index label may differ from the publisher. Only explicit
            # aliases in this company can be retried against the same page.
            aliases = {'MiniMax': 'MiniMax稀宇科技', '月之暗面': 'Kimi智能助手'}
            alias = aliases.get(account)
            if alias not in targets()[company]:
                raise
            return parse_article(source, alias, url, now)
    try:
        row = parse(read_page(url))
        evidence = url
    except (ValueError, requests.RequestException) as primary:
        if str(primary) in {"account_mismatch", "account_id_mismatch", "future_publication_date", "wechat_verification_required"}:
            raise
        evidence = f"https://web.archive.org/web/{now.year}id_/{url}"
        try:
            row = parse(read_page(evidence))
        except (ValueError, requests.RequestException) as fallback:
            # Keep the original reason, even if the archive has no copy.
            primary.archive_failure = fallback
            raise primary from None
    row.update(company_id=company, evidence_url=evidence)
    known = identity(company, row['account_name']) or identity(company, account)
    if known and row.get('account_id') and row['account_id'] != known['account_id']:
        raise ValueError('account_id_mismatch')
    return row


def eligible_rows(payload, now):
    if not isinstance(payload, dict) or payload.get("schema") != SCHEMA or not isinstance(payload.get("accounts"), dict):
        raise ValueError("invalid_wechat_accounts_schema")
    allowed = targets()
    for company, rows in payload["accounts"].items():
        if company not in allowed or not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict) or row.get("account_verified") is not True:
                continue
            if normalized_name(row.get("account_name")) not in {normalized_name(n) for n in allowed[company]}:
                continue
            known = identity(company, row.get('account_name'))
            if known and row.get('account_id') and row['account_id'] != known['account_id']:
                continue
            try:
                url = canonical_url(row.get("url"))
            except ValueError:
                continue
            verified_at = published_datetime(row.get("verified_at"))
            evidence = row.get("evidence_url")
            try:
                canonical_evidence_url(evidence, url)
            except ValueError:
                continue
            if not isinstance(row.get("title"), str) or not row["title"].strip() or not verified_at or verified_at > now:
                continue
            # Allowlist fields; no arbitrary candidate/page metadata enters Radar.
            byline = row.get("published_as")
            if byline is not None and (not known or byline not in known.get("publisher_names", [])
                                       or row.get("account_id") != known["account_id"]):
                continue
            yield company, {"url": url, **({"published_as": byline} if byline else {})} | {k: row.get(k) for k in (
                "title", "account_name", "published", "verified_at", "account_verified", "evidence_url"
            )} | ({'account_id': row['account_id']} if row.get('account_id') else {})


def sync(payload, existing, now, verifier=verify_candidate, expected_accounts=None, max_candidates_per_account=10):
    allowed = targets()
    if not isinstance(payload, dict) or not isinstance(payload.get("searches"), list) or not isinstance(payload.get("candidates"), list):
        raise ValueError("invalid_wechat_candidates_schema")
    searches = payload.get("searches", [])
    errors, rejected = [], []
    target_names = {name for names in allowed.values() for name in names}
    if expected_accounts is not None:
        expected = set(expected_accounts)
        if not expected <= target_names:
            raise ValueError("unknown_expected_account")
        target_names = expected
    successful_searches = {s.get("account_name") for s in searches if isinstance(s, dict) and s.get("ok") is True and isinstance(s.get("account_name"), str)} & target_names
    for name in sorted(target_names):
        if name not in successful_searches:
            detail = next((s.get('error') for s in searches if isinstance(s, dict) and s.get('account_name') == name), None)
            safe = detail if isinstance(detail, str) and re.fullmatch(r'[A-Za-z0-9_:-]{1,100}', detail) else 'search_failed_or_not_run'
            errors.append({"account_name": name, "error": safe})
    rows_by_company = {company: {} for company in allowed}
    if existing:
        for company, row in eligible_rows(existing, now):
            rows_by_company[company][row["url"]] = row
    candidates, counts, seen = [], {}, set()
    for candidate in payload.get("candidates", []):
        if not isinstance(candidate, dict):
            errors.append({"error": "invalid_candidate"})
            continue
        name = candidate.get("account_name")
        if not isinstance(name, str) or candidate.get("company_id") not in allowed or name not in allowed[candidate["company_id"]]:
            errors.append({"error": "unknown_target_account"})
            continue
        try:
            url = canonical_url(candidate.get("url"))
        except ValueError:
            errors.append({"account_name": name, "error": "not_a_public_wechat_article"})
            continue
        key = (candidate.get("company_id"), name, url)
        if key in seen or counts.get(name, 0) >= max_candidates_per_account:
            continue
        seen.add(key)
        counts[name] = counts.get(name, 0) + 1
        candidates.append(candidate | {"url": url})
    def failure_code(exc):
        if isinstance(exc, requests.HTTPError) and exc.response is not None:
            return f"http_{exc.response.status_code}"
        if isinstance(exc, requests.RequestException):
            return type(exc).__name__
        return str(exc) if isinstance(exc, ValueError) else "unknown"

    verified_urls = {(company, normalized_name(r["account_name"]), r["url"])
                     for company, rows in rows_by_company.items() for r in rows.values()
                     if published_datetime(r.get("published"))}
    by_account = {name: Counter() for name in target_names}
    for c in candidates:
        by_account.setdefault(c['account_name'], Counter())['candidates'] += 1
    def checked(candidate):
        try:
            known = identity(candidate['company_id'], candidate['account_name'])
            account_id = parse_qs(urlparse(candidate['url']).query).get('__biz', [None])[0]
            if known and account_id and account_id != known['account_id']:
                raise ValueError('account_id_mismatch')
            return candidate, verifier(candidate, now), None
        except (ValueError, requests.RequestException) as exc:
            error = {"error": failure_code(exc)}
            if hasattr(exc, 'archive_failure'):
                error["archive_error"] = failure_code(exc.archive_failure)
            return candidate, None, error
    added = verified = 0
    new_keys = set()
    with ThreadPoolExecutor(max_workers=2) as pool:
        for candidate, row, error in pool.map(checked, candidates):
            name = candidate["account_name"]
            counts = by_account[name]
            if error:
                previously_verified = (candidate["company_id"], normalized_name(name), candidate["url"]) in verified_urls
                rejected_item = error["error"] in {"account_mismatch", "account_id_mismatch", "future_publication_date"}
                group = "rejected" if rejected_item else "failed"
                counts[group] += 1
                if previously_verified:
                    counts["previously_verified"] += 1
                destination = rejected if rejected_item else errors
                destination.append({"account_name": name, "url": candidate["url"],
                                    "previously_verified": previously_verified, **error})
                continue
            counts["verified"] += 1
            company = row.pop("company_id")
            previous = rows_by_company[company].get(row["url"])
            added += int(previous is None)
            if previous is None:
                new_keys.add((company, row['url']))
            verified += 1
            if previous and not row["published"]:
                row["published"] = previous.get("published")
            rows_by_company[company][row["url"]] = row
    accounts = {}
    for company, rows in rows_by_company.items():
        # Cap each real account, not each company with several distinct accounts.
        by_name = {}
        for row in rows.values():
            by_name.setdefault(normalized_name(row["account_name"]), []).append(row)
        accounts[company] = []
        for rows in by_name.values():
            distinct = {}
            for row in rows:
                # Preserve undated items separately. Prefer a stable short
                # link over another token for the same dated article.
                key = (row['title'].strip(), published_datetime(row.get('published')) or row['url'])
                prior = distinct.get(key)
                if prior is None or len(row['url']) < len(prior['url']):
                    distinct[key] = row
            accounts[company].extend(retained_account_rows(list(distinct.values()), now))
    covered_accounts = {normalized_name(row["account_name"]) for rows in accounts.values() for row in rows}
    added = sum((company, r['url']) in new_keys for company, rows in accounts.items() for r in rows)
    fresh = sum(bool(published_datetime(r.get('published'))) and now - timedelta(hours=24) <= published_datetime(r['published']) <= now
                for rows in accounts.values() for r in rows)
    pilot_recent = {record['account_name']: sum(r['account_name'] == record['account_name'] and bool(published_datetime(r.get('published')))
                        and now - timedelta(days=7) <= published_datetime(r['published']) <= now for r in accounts.get(record['company_id'], []))
                    for record in json.loads(CONFIG.read_text(encoding='utf-8')).get('identities', [])}
    return {"schema": SCHEMA, "updated": now.astimezone(SHANGHAI).date().isoformat(),
            "accounts": accounts, "last_run": {"at": iso(now), "ok": not errors,
                "searched_accounts": len(successful_searches), "candidates": len(candidates),
                "covered_companies": sum(bool(rows) for rows in accounts.values()),
                "covered_accounts": len(covered_accounts),
                "verified": verified, "added": added, "recent_24h": fresh,
                "rejected": len(rejected),
                "checks_by_account": {k: dict(v) for k, v in sorted(by_account.items())},
                "rejection_counts": dict(Counter(r["error"] for r in rejected)),
                "pilot_recent_7d": pilot_recent, "errors": errors}}


def load_radar_rows(path, now, window_hours=24):
    # Ingestion is independent of the reader's window. Verified old articles
    # belong in the archive even when discovered after a weekend or an outage.
    status = {"site_id": "wechat_bridge", "site_name": "官方公众号", "ok": True,
              "item_count": 0, "duration_ms": 0, "error": None, "skipped": False}
    path = Path(path)
    if not path.exists():
        return [], status | {"skipped": True, "skip_reason": "no_wechat_accounts_file"}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        rows, seen = [], set()
        missing_date = 0
        future_date = 0
        recent_count = 0
        for company, row in eligible_rows(payload, now):
            published = published_datetime(row["published"])
            missing_date += int(published is None)
            future_date += int(bool(published and published > now))
            if not published or published > now or row["url"] in seen:
                continue
            seen.add(row["url"])
            recent_count += int(published >= now - timedelta(hours=window_hours))
            rows.append(row | {"company_id": company, "published_at": published})
        last_run = payload.get("last_run", {})
        if not isinstance(last_run, dict) or not isinstance(last_run.get("errors", []), list):
            raise ValueError("invalid_wechat_discovery_status")
        refreshed = published_datetime(last_run.get("at"))
        stale = not refreshed or refreshed > now or now - refreshed > timedelta(hours=30)
        status.update(item_count=len(rows), recent_window_item_count=recent_count,
                      historical_item_count=len(rows) - recent_count,
                      undated_count=missing_date, future_date_count=future_date, stale=stale,
                      discovery={key: last_run.get(key) for key in ("at", "ok", "searched_accounts", "candidates", "verified", "added", "covered_companies", "covered_accounts", 'recent_24h', 'rejected', 'rejection_counts', 'pilot_recent_7d', 'collection_state', 'collector', 'coverage_complete', 'account_coverage')},
                      failed_candidates=len(last_run.get("errors", [])), ok=last_run.get("ok") is True and not stale,
                      error="wechat_snapshot_stale" if stale else (None if last_run.get("ok") is True else "wechat_discovery_incomplete"))
        return rows, status
    except (ValueError, OSError, TypeError) as exc:
        return [], status | {"ok": False, "error": type(exc).__name__}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidates", type=Path, help="Agent search results JSON; no search snippets trusted as metadata")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--list-targets", action="store_true")
    args = parser.parse_args()
    if args.list_targets:
        print(json.dumps(targets(), ensure_ascii=False, indent=2))
        return 0
    if not args.candidates:
        parser.error("--candidates is required")
    now = datetime.now(UTC)
    existing = json.loads(args.output.read_text(encoding="utf-8")) if args.output.exists() else None
    payload = json.loads(args.candidates.read_text(encoding="utf-8"))
    result = sync(payload, existing, now, max_candidates_per_account=max(10, len(payload['candidates'])))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=args.output.parent, delete=False) as handle:
        json.dump(result, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
        temporary = Path(handle.name)
    temporary.replace(args.output)
    run = result["last_run"]
    print(json.dumps({"output": str(args.output), "covered_companies": sum(bool(rows) for rows in result["accounts"].values()), **run}, ensure_ascii=False))
    return 0 if run["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
