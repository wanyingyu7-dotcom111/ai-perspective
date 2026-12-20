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
    session.get.side_effect=[first,fail,fail]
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
