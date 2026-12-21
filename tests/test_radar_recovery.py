from datetime import datetime, timezone
from unittest.mock import Mock
import requests
import pytest
from bs4 import BeautifulSoup
from scripts import update_news as news, wechat_sources as wx
from scripts.focus_official_updates import changelog_rows, SOURCES

NOW = datetime(2026,12,21,tzinfo=timezone.utc)

def test_grok_dates_and_versions():
    soup = BeautifulSoup(''.join(f'<article id="{v}"><time datetime="2026-12-18"></time><h3>Update</h3><ul><li>Read aloud</li></ul></article>' for v in ['2026-12-18','v1.2','2026-12-19','misc']), 'html.parser')
    rows = changelog_rows(soup, SOURCES[1])
    assert [news.normalize_url(r['url']).split('#')[-1] for r in rows] == ['2026-12-18','v1.2']
    assert rows[0]['summary'] == 'Read aloud'

@pytest.mark.parametrize('fn', [news.fetch_aihot, news.fetch_aihot_focus])
def test_partial_retains_items(fn,monkeypatch):
    monkeypatch.setattr(news.time,'sleep',lambda x: None)
    first = Mock()
    first.json.return_value={'schemaVersion':1,'page':{'hasMore':True,'nextCursor':'abc'},'items':[
        {'title':'Cursor AI Agent release','score':90,'selected':True,'source':{'name':'Cursor'},
         'links':{'original':'https://x.com/cursor_ai/status/123'},'publishedAt':'2026-12-20T01:00:00Z'}]}
    fail = requests.Response()
    fail.status_code = 522
    session = Mock()
    session.get.side_effect=[first,fail,fail] + [requests.Timeout()] * 4
    assert len(fn(session,NOW)) == 1
    assert fn.last_coverage['error']=='aihot_http_522'
    assert fn.last_coverage['pages']==1

def test_block_stops_second_collector():
    session = news.create_session()
    fail = requests.Response()
    fail.status_code = 567
    session.get = Mock(return_value=fail)
    with pytest.raises(ValueError, match='567'):
        news.fetch_aihot(session,NOW)
    with pytest.raises(ValueError, match='cooldown'):
        news.fetch_aihot_focus(session,NOW)
    assert session.get.call_count == 1

def test_iris_empty_page():
    session = Mock()
    session.get.return_value.text = '<html></html>'
    with pytest.raises(ValueError, match='iris_feed_list_missing'):
        news.fetch_iris(session,NOW)

def test_wechat_challenge():
    with pytest.raises(ValueError, match='wechat_verification_required'):
        wx.parse_article('<div>当前环境异常，完成验证后即可继续访问</div>','腾讯元宝','',NOW)


def test_wechat_original_and_archive_failures_stay_separate(monkeypatch):
    from scripts.publish_wechat_snapshot import public_snapshot
    url = 'https://mp.weixin.qq.com/s/public_short_id'
    def fail(url):
        response = requests.Response()
        response.status_code = 404 if 'web.archive.org/' in url else 503
        response.raise_for_status()
    monkeypatch.setattr(wx, 'read_page', fail)
    payload = {'searches':[{'account_name':'DeepSeek','ok':True}],
               'candidates':[{'url':url,'company_id':'deepseek','account_name':'DeepSeek'}]}
    old = {'schema':wx.SCHEMA, 'accounts':{'deepseek':[dict(
        title='Test', url=url, evidence_url=url, published='2026-12-17', account_name='DeepSeek',
        account_verified=True, verified_at='2026-12-19')]}}
    result = wx.sync(payload, old, NOW, expected_accounts=['DeepSeek'])
    result['last_run']['checks_by_account']['OTHER']={'PRIVATE':1}
    safe = public_snapshot(result, NOW)
    assert public_snapshot(safe,NOW) == safe
    assert safe['last_run']['errors'] == [dict(error='http_503',archive_error='http_404',
                                              account_name='DeepSeek',previously_verified=True)]
    assert safe['last_run']['checks_by_account'] == {'DeepSeek':dict(candidates=1,failed=1,previously_verified=1)}
    assert safe['last_run']['added'] == 0 and safe['last_run']['verified'] == 0
    assert len(safe['accounts']['deepseek']) == 1


def test_wechat_prefers_publisher_id_over_surrounding_text():
    source = '<div class="rich_media_meta_nickname">作者 <a id="js_name">DeepSeek</a></div><h1 id="activity-name">Test</h1>'
    url = 'https://mp.weixin.qq.com/s/test'
    assert wx.parse_article(source,'DeepSeek',url,NOW)['account_name']=='DeepSeek'
    with pytest.raises(ValueError, match='account_mismatch'):
        wx.parse_article(source,'作者 DeepSeek',url,NOW)

@pytest.mark.parametrize("field", ["var biz = 'Mzk0NzY4MjM5MA=='", "window.biz = '' || 'Mzk0NzY4MjM5MA=='", "", "var biz = 'AAAA'", "var other = {biz:'Mzk0NzY4MjM5MA=='}"])
def test_verified_publisher_name(monkeypatch, field):
    candidate = dict(company_id='hunyuan', account_name='腾讯元宝',
                     url='https://mp.weixin.qq.com/s/NUA19rDvJw41XYD6H4m9Fg')
    page = '<span id="js_name">元宝</span><h1 id="activity-name">测试</h1><script>\n' + field + ';</script>'
    monkeypatch.setattr(wx, 'read_page', lambda url: page)
    if field.startswith(('var biz', 'window.biz')) and 'AAAA' not in field:
        row = wx.verify_candidate(candidate, NOW)
        assert (row['account_name'], row['published_as']) == ('腾讯元宝', '元宝')
        assert row['account_id'] == 'Mzk0NzY4MjM5MA=='
    else:
        with pytest.raises(ValueError, match='account_id_mismatch'):
            wx.verify_candidate(candidate, NOW)
    with pytest.raises(ValueError, match='account_mismatch'):
        wx.verify_candidate(dict(candidate, company_id='ant', account_name='蚂蚁百灵'), NOW)

def test_iris_fallback_balances_and_deduplicates(monkeypatch):
    monkeypatch.setattr(news, 'DISCUSSION_FETCH_CAP', 2)
    def feed(*names):
        data = ''.join(f'<item><title>{n}</title><link>https://example.org/{n}</link><pubDate>2026-12-20</pubDate></item>' for n in names)
        return Mock(content=f'<rss>{data}</rss>'.encode())
    client = Mock()
    client.get.side_effect = [requests.Timeout(), feed('a','b'), feed('c','a'), requests.Timeout()]
    assert [r.title for r in news.fetch_iris(client, NOW)] == ['a','c']
    assert news.fetch_iris.last_coverage['partial']

def test_breakfast_sitemap_crosscheck():
    import json
    link = 'https://aibreakfast.beehiiv.com/p/issue'
    sitemap = f'<urlset><url><loc>{link}</loc><lastmod>2026-12-20</lastmod></url></urlset>'
    client = Mock()
    client.get.side_effect = [requests.Timeout(), Mock(content=sitemap.encode())]
    row = dict(url=link, title='New issue', publishedDate='2026-12-19', text='Dec 18, 2026')
    payload = json.dumps(dict(results=[row, row, dict(row, url=link+'-unlisted')]))
    client.post.return_value.text = json.dumps(dict(result=dict(content=[dict(type='text', text=payload)])))
    rows = news.fetch_ai_breakfast(client, NOW)
    assert len(rows) == 1 and rows[0].published_at.day == 18
    assert news.fetch_ai_breakfast.last_coverage['pending'] == 0
    client.get.side_effect = [requests.Timeout(), Mock(content=sitemap.encode())]
    client.post.side_effect = requests.Timeout()
    with pytest.raises(ValueError, match='no_matches'):
        news.fetch_ai_breakfast(client, NOW)
    assert news.fetch_ai_breakfast.last_coverage['pending_urls'] == [link]


def test_aihot_official_lists_on_outage(monkeypatch):
    monkeypatch.setattr(news.time, 'sleep', lambda _: None)
    def get(url, **kwargs):
        if url == news.AIHOT_ITEMS_API_URL:
            r = requests.Response()
            r.status_code = 522
            return r
        if url.endswith('.xml'):
            data = '<rss><channel>'
            for uid in (['123', 'wechat'] if url.endswith('feed.xml') else ['123', '456', 'old']):
                link = 'https://mp.weixin.qq.com/s/abc' if uid == 'wechat' else 'https://x.com/cursor_ai/status/' + uid
                year = 2024 if uid == 'old' else 2026
                data += f"""<item><guid>{uid}</guid><title>Cursor AI Agent release</title>
                    <link>https://aihot.news/items/{uid}</link>
                    <description><![CDATA[<p>New features</p><a href="{link}">阅读原文</a>]]></description>
                    <pubDate>Sun, 20 Dec {year} 08:30:00 GMT</pubDate>
                    <author>noreply@aihot.news (Cursor)</author></item>"""
            data += '</channel></rss>'
        else:
            data = '<article data-item-id="123"><span title="AI 评分 86/100"></span></article>'
        return Mock(status_code=200, content=data.encode())
    session = Mock()
    session.get.side_effect = get
    selected = news.fetch_aihot(session, NOW)
    assert len(selected) == 1 and selected[0].meta['aihot_score'] == 86
    assert selected[0].published_at.hour == 8
    focus = news.fetch_aihot_focus(session, NOW)
    assert {r.url.rsplit('/', 1)[-1] for r in focus} == {'123', '456'}
    assert news.fetch_aihot_focus.last_coverage['web']['unique'] == 3
    assert news.fetch_aihot.last_coverage['error'] == 'aihot_http_522'
    assert [c.args[0] for c in session.get.call_args_list if c.args[0] != news.AIHOT_ITEMS_API_URL] == [
        'https://aihot.news/', 'https://aihot.news/feed.xml',
        'https://aihot.news/all', 'https://aihot.news/feed/all.xml']
    first = Mock()
    first.json.return_value = dict(schemaVersion=1, page=dict(hasMore=True, nextCursor='b'),
        items=[dict(title='API original', score=96, links={'original': selected[0].url})])
    session.get.side_effect = [first, get(news.AIHOT_ITEMS_API_URL), get(news.AIHOT_ITEMS_API_URL)]
    assert [r.title for r in news.fetch_aihot(session, NOW)] == ['API original']
    assert news.fetch_aihot.last_coverage['web_added'] == 0
