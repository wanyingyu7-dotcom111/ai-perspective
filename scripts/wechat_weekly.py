"""Local, read-only seven-day AIHOT fallback. Run python3 scripts/wechat_weekly.py."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import subprocess
import time
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[1]
BRIDGE = 'https://wanyingyu7-dotcom111.github.io/ai-perspective/data/bridge/wechat-accounts.json'
INDEX = 'https://aihot.news/api/v1/items?mode=all&window=7d&by=published&limit=100'
SHORT = re.compile(r'https://mp\.weixin\.qq\.com/s/([A-Za-z0-9_-]+)(?:[?#].*)?')
QUERIES = ('千问 通义 灵光 阿福 支付宝 蚂蚁 豆包 飞书 元宝 Qoder 智能体 Kimi 钉钉 百度智能云 MiniMax '
           '腾讯混元 通义实验室 火山引擎 DeepSeek 智谱 阿里云 百度 夸克 扣子 蚂蚁集团 阿宝 月之暗面 '
           '字节跳动 豆包工作 QBot 小红书技术 小豆 京东JoyAI 可灵AI 龙猫LongCat 生数科技 昆仑万维').split()


def fetch(url):
    return json.loads(subprocess.check_output(
        ['curl', '-fsS', '--compressed', '--max-time', '15', '--retry', '1', '--retry-max-time', '20', url]))


def within(stamp, now):
    try:
        return now - timedelta(days=7) <= datetime.fromisoformat(stamp.replace('Z', '+00:00')) <= now
    except (ValueError, TypeError, AttributeError):
        return False


def collect(now, names, previous, get=fetch):
    rows = {r['url']: r for r in previous if within(r['published'], now) and r['account'] in names}
    pages, errors, seen = 0, [], set()
    for q in [''] + QUERIES:
        params = {'q': q} if q else {}
        try:
            for _ in range(65):
                data = get(INDEX + ('&' + urlencode(params) if params else ''))
                if data.get('schemaVersion') != 1 or not isinstance(data['items'], list):
                    raise ValueError('schema')
                pages += 1
                for item in data['items']:
                    label = item['source']['name']
                    if not label.startswith('公众号：') or not within(item.get('publishedAt'), now):
                        continue
                    name = re.split(r'（| \(', label[4:])[0].strip()
                    link = SHORT.fullmatch(item['links'].get('original') or '')
                    if name not in names or not link:
                        continue
                    url = 'https://mp.weixin.qq.com/s/' + link[1]
                    seen.add(url)
                    rows[url] = dict(account=name, url=url, published=item['publishedAt'],
                                     title=item.get('originalTitle') or item['title'])
                page = data['page']
                if not page['hasMore']:
                    break
                cursor = page['nextCursor']
                if not cursor or params.get('cursor') == cursor:
                    raise ValueError('cursor')
                params['cursor'] = cursor
                time.sleep(.3)
            else:
                errors.append([q, 'page_limit'])
        except (subprocess.CalledProcessError, ValueError, KeyError, TypeError, AttributeError) as exc:
            errors.append([q or 'all', type(exc).__name__])
            if len(errors) >= 5:
                break
        time.sleep(.35)
    return dict(at=now.isoformat(), pages=pages, errors=errors, live=len(seen),
                items=sorted(rows.values(), key=lambda r: r['published'], reverse=True))


def reconcile(report, bridge):
    known = {r['url'] for group in bridge['accounts'].values() for r in group if r.get('account_verified')}
    missing = {}
    for row in report['items']:
        if row['url'] not in known:
            missing.setdefault(row['account'], []).append(SHORT.fullmatch(row['url'])[1])
    report.update(bridge_at=bridge['last_run']['at'], pending=missing, missing=sum(map(len, missing.values())))


if __name__ == '__main__':
    out = ROOT / 'local-wechat-7d.json'
    old = json.loads(out.read_text())['items'] if out.exists() else []
    names = set(sum(json.loads((ROOT / 'config/wechat_sources.json').read_text())['companies'].values(), []))
    result = collect(datetime.now(timezone.utc), names, old)
    try:
        reconcile(result, fetch(BRIDGE + '?_cb=' + str(time.time_ns())))
    except (subprocess.CalledProcessError, ValueError, TypeError, KeyError):
        result['errors'].append(['bridge', 'unavailable'])
    temp = out.with_suffix('.tmp')
    temp.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n')
    temp.replace(out)
    print({k: v for k, v in result.items() if k not in ('items', 'pending')}, len(result['items']))
    raise SystemExit(2 if result['errors'] else 0)
