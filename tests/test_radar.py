from datetime import date, datetime, timedelta, timezone
from contextlib import closing
from email.utils import format_datetime
import io
import json
import re
import sqlite3
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from bs4 import BeautifulSoup
import requests
from urllib3.response import HTTPResponse

from radar.core import Radar, collection_lock
from radar.topics import canonical_url, classify, plain, safe_url
from radar.web import create_app

UTC = timezone.utc
NOW = datetime(2026, 11, 2, 8, tzinfo=UTC)


def source(id="main", **kwargs):
    return {"id": id, "name": id, "kind": "rss", "url": f"https://{id}.example.org/feed",
            "category": "项目", "priority": 5, "topics": ["GPU 与调度"], **kwargs}


class RadarFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.clock = patch("radar.core.utcnow", return_value=NOW)
        self.clock.start()
        self.addCleanup(self.clock.stop)
        for target in ('radar.web.utcnow', 'radar.personalization.utcnow'):
            fixed_clock = patch(target, return_value=NOW)
            fixed_clock.start()
            self.addCleanup(fixed_clock.stop)
        self.addCleanup(self.tmp.cleanup)
        self.radar = self.make_radar([source()])

    def make_radar(self, sources):
        config = self.root / "sources.json"
        config.write_text(json.dumps({"sources": sources, "timezone": "Asia/Shanghai"}), encoding="utf-8")
        return Radar(self.root / "data", config)

    def add(self, id, title="GPU scheduling architecture", published=NOW, link=None, feed=None, **kwargs):
        feed = feed or self.radar.sources[0]["url"]
        with self.radar.reader() as reader:
            reader.add_entry({"feed_url": feed, "id": id, "title": title,
                              "link": link or f"https://example.org/{id}", "published": published,
                              "summary": "GPU sharing and inference performance", **kwargs})

    def assess(self, scores=None):
        ai = self.radar.personalizer
        config = ai.load()
        config["settings"].update(enabled=True, automatic=False, base_url="http://127.0.0.1:1/v1", model="fixture")
        ai.save(**config)
        with ai.db() as db:
            for entry in self.radar.entries():
                result = {"title": entry["title"], "score": (scores or {}).get(entry["id"], 85),
                          "decision": "read", "confidence": "medium", "summary": "测试摘录要点",
                          "reason": "与当前研究画像有关", "next_step": "核验实验设置"}
                db.execute("INSERT OR REPLACE INTO cache VALUES(?,?,?)",
                           (ai.key(entry, config), json.dumps(result), NOW.isoformat()))


class RadarTest(RadarFixture):
    def test_agent_topic_recognizes_ai_workloads_without_matching_generic_agents(self):
        for title in ('AI Agent runtime', 'Agentic workload orchestration', '智能体任务执行隔离'):
            with self.subTest(title=title):
                item = classify(title, '', source(topics=[]))
                self.assertIn('AI Agent 系统', item['topics'])
                self.assertEqual(item['primary_topic'], 'AI Agent 系统')
                self.assertIn('任务完成时间', item['reason'])
        for title in ('HTTP user agent header', 'Monitoring agent installation', 'Agent-based physics simulation'):
            with self.subTest(title=title):
                self.assertNotIn('AI Agent 系统', classify(title, '', source(topics=[]))['topics'])

    def test_agent_priority_can_be_saved_and_used_in_candidate_boost_without_model_calls(self):
        from radar.personalization import profile_boost
        self.radar = self.make_radar([source(topics=[])])
        cfg = self.radar.personalizer.load()
        cfg['profile'].update(topics=['Agent 执行环境与资源管理'], keywords='')
        with patch('radar.personalization.requests.post') as model:
            self.radar.personalizer.save(**cfg)
            html = create_app(self.radar).test_client().get('/personalization').get_data(as_text=True)
            soup = BeautifulSoup(html, 'html.parser')
            self.assertTrue(soup.select_one('input[name="topics"][value="Agent 执行环境与资源管理"]').has_attr('checked'))
            self.assertEqual(profile_boost({'title': 'AI Agent runtime', 'summary': '', 'topics': ['AI Agent 系统']}, cfg['profile']), 4)
            model.assert_not_called()

    def test_text_cache_reuses_only_identical_content_and_preserves_html_cleanup(self):
        from radar import topics
        plain.cache_clear()
        with patch('radar.topics.BeautifulSoup', wraps=topics.BeautifulSoup) as parse:
            for _ in range(2):
                self.assertEqual(plain('<b>GPU &amp; AI</b><script>hidden()</script>'), 'GPU & AI')
            self.assertEqual(plain('<b>GPU &amp; cloud</b><script>hidden()</script>'), 'GPU & cloud')
            self.assertEqual(parse.call_count, 2)

    def test_reading_does_not_rewrite_entries_or_wait_for_another_writer(self):
        self.add('one')
        with closing(sqlite3.connect(self.radar.database, timeout=0.1)) as writer:
            writer.execute('BEGIN IMMEDIATE')
            with self.radar.reader() as reader:
                self.assertEqual(len(list(reader.get_entries())), 1)
            self.assertEqual(len(self.radar.entries()), 1)
            self.assertEqual(len(self.radar.source_health()), 1)

    def test_publication_date_not_first_discovery_controls_digest(self):
        self.add("old", published=NOW - timedelta(days=10))
        self.add("today")
        self.assess()
        self.assertEqual([e["id"] for e in self.radar.select(self.radar.entries(), NOW.date())], ["today"])

    def test_timezone_boundary_future_and_undated(self):
        self.add("local-today", published=datetime(2026, 11, 1, 17, tzinfo=UTC))
        self.add("yesterday", published=datetime(2026, 11, 1, 15, tzinfo=UTC))
        self.add("future", published=NOW + timedelta(days=1))
        self.add("undated", published=None)
        self.assess()
        ids = [e["id"] for e in self.radar.select(self.radar.entries(), NOW.date())]
        self.assertEqual(ids, ["local-today"])
        self.assertIn("undated", [e["id"] for e in self.radar.entries()])

    def test_cross_source_dedup_preserves_all_refs_and_saved_state(self):
        self.radar = self.make_radar([source(), source("other")])
        self.add("one", link="https://example.org/post?utm_source=cncf")
        self.add("two", link="https://example.org/post/", feed=self.radar.sources[1]["url"])
        with self.radar.reader() as reader:
            reader.set_entry_important((self.radar.sources[1]["url"], "two"), True)
        items = self.radar.entries()
        self.assertEqual(len(items), 1)
        self.assertEqual(len(items[0]["refs"]), 2)
        self.assertTrue(items[0]["important"])

    def test_same_version_number_in_different_projects_is_not_duplicate(self):
        self.radar = self.make_radar([source(category="版本"), source("other", category="版本")])
        self.add("one", title="v1.0.0", feed=self.radar.sources[0]["url"])
        self.add("two", title="v1.0.0", feed=self.radar.sources[1]["url"])
        self.assertEqual(len(self.radar.entries()), 2)

    def test_reused_title_at_different_dates_is_not_duplicate(self):
        self.radar = self.make_radar([source(), source("other")])
        self.add("old", published=NOW - timedelta(days=10))
        self.add("new", feed=self.radar.sources[1]["url"])
        self.assertEqual(len(self.radar.entries()), 2)

    def test_interrupted_collection_is_due_immediately_on_restart(self):
        self.radar.save_run({"started": NOW.isoformat(), "status": "running", "finished": None})
        self.assertEqual(self.radar.next_run(), NOW)
        self.radar.save_run({"started": NOW.isoformat(), "status": "ok", "finished": NOW.isoformat()})
        self.assertEqual(self.radar.next_run(), NOW + timedelta(hours=4))

    def test_pre_release_is_labelled(self):
        self.radar = self.make_radar([source(category="版本")])
        self.add("rc", title="v2.0.0-rc1")
        self.add("stable", title="v2.0.0 source architecture release")
        self.add("pre", title="v0.3.14-pre-3")
        stages = {e["id"]: e["stage"] for e in self.radar.entries()}
        self.assertEqual(stages["rc"], "预发布版本")
        self.assertEqual(stages["pre"], "预发布版本")
        self.assertNotEqual(stages["stable"], "预发布版本")

    def test_untrusted_content_and_canonical_urls(self):
        self.assertEqual(plain('<script>secret()</script><b>GPU</b> <style>bad</style> sharing'), "GPU sharing")
        for url in ("javascript:alert(1)", "https://bad:port/", "https://user:pw@host/", "https://host/\nheader"):
            self.assertEqual(safe_url(url), "")
        self.assertEqual(canonical_url("https://arxiv.org/pdf/2601.12345v2.pdf"), "https://arxiv.org/abs/2601.12345")
        self.assertEqual(canonical_url("https://www.example.org/p/?utm_medium=x&a=1#part"), "https://example.org/p?a=1")

    def test_source_failure_keeps_existing_data_and_last_success(self):
        self.add("existing")
        with self.radar.reader() as reader:
            self.radar.set_health(reader, self.radar.sources[0])
        with patch("requests.sessions.Session.send", side_effect=requests.ConnectionError("offline")):
            run = self.radar.collect()
        self.assertEqual(run["status"], "error")
        self.assertEqual(len(self.radar.entries()), 1)
        self.assertTrue(self.radar.source_health()[0]["succeeded"])
        self.assertIn("offline", self.radar.source_health()[0]["error"])

    def test_real_feed_parser_and_conditional_fetch_are_idempotent(self):
        xml = (Path(__file__).parent / "fixtures/feed.xml").read_text(encoding="utf-8")
        xml = xml.replace("__PUBLISHED__", format_datetime(NOW)).encode()
        conditional = []
        def send(session, request, **kwargs):
            response = requests.Response()
            response.request, response.url = request, request.url
            response.headers.update({"Content-Type": "application/rss+xml", "ETag": '"fixture-v1"'})
            is_conditional = request.headers.get("If-None-Match") == '"fixture-v1"'
            conditional.append(is_conditional)
            response.status_code = 304 if is_conditional else 200
            response.raw = HTTPResponse(body=io.BytesIO(b"" if is_conditional else xml), preload_content=False)
            return response
        with patch("requests.sessions.Session.send", new=send):
            first = self.radar.collect()
            second = self.radar.collect()
        self.assertEqual(first["status"], "ok")
        self.assertEqual(first["new"], 1)
        self.assertEqual(second["new"], 0)
        self.assertEqual(second["status"], "ok")
        self.assertEqual(conditional, [False, True])
        self.assertEqual(len(self.radar.entries()), 1)
        self.assertNotIn("unsafe", self.radar.entries()[0]["summary"])

    def test_feed_failure_does_not_stop_healthy_source(self):
        self.radar = self.make_radar([source(), source("other")])
        xml = (Path(__file__).parent / "fixtures/feed.xml").read_text(encoding="utf-8").replace("__PUBLISHED__", format_datetime(NOW)).encode()
        def send(session, request, **kwargs):
            if "main.example" in request.url:
                raise requests.ConnectionError("offline")
            response = requests.Response()
            response.request, response.url, response.status_code = request, request.url, 200
            response.headers["Content-Type"] = "application/rss+xml"
            response.raw = HTTPResponse(body=io.BytesIO(xml), preload_content=False)
            return response
        with patch("requests.sessions.Session.send", new=send):
            run = self.radar.collect()
        self.assertEqual((run["status"], run["ok"], run["failed"]), ("partial", 1, 1))
        self.assertEqual(len(self.radar.entries()), 1)

    def test_github_updates_keep_first_seen_and_correct_stage(self):
        self.radar = self.make_radar([source(kind="github_search", query="repo:kubernetes/enhancements is:pr")])
        item = {"html_url": "https://github.com/kubernetes/enhancements/pull/1", "title": "GPU scheduling KEP",
                "created_at": "2026-10-01T01:00:00Z", "updated_at": "2026-11-02T01:00:00Z", "body": "design",
                "state": "open", "pull_request": {"merged_at": None}}
        response = requests.Response()
        response.status_code = 200
        def payload():
            return {"total_count": 1, "items": [item]}
        with patch("requests.Session.get", return_value=response), patch.object(response, "json", side_effect=payload):
            self.assertEqual(self.radar.collect()["new"], 1)
            before = self.radar.entries()[0]
            with self.radar.reader() as reader:
                reader.set_entry_important((self.radar.sources[0]["url"], item["html_url"]), True)
            item["updated_at"] = "2026-11-02T02:00:00Z"
            item["state"] = "closed"
            item["pull_request"]["merged_at"] = item["updated_at"]
            self.assertEqual(self.radar.collect()["modified"], 1)
        after = self.radar.entries()[0]
        self.assertEqual(before["first_seen"], after["first_seen"])
        self.assertTrue(after["important"])
        self.assertEqual(after["stage"], "提案已合并")
        self.assertEqual(after["date"], datetime(2026, 11, 2, 2, tzinfo=UTC))

    def test_github_rate_limit_is_reported(self):
        self.radar = self.make_radar([source(kind="github_search", query="repo:kubernetes/enhancements is:pr")])
        response = requests.Response()
        response.status_code = 403
        with patch("requests.Session.get", return_value=response):
            run = self.radar.collect()
        self.assertEqual(run["status"], "error")
        self.assertIn("限流", run["errors"][0]["error"])

    def test_export_uses_ai_scores_and_same_ten_item_limit(self):
        self.radar = self.make_radar([source(str(i), category="版本") for i in range(5)])
        for i in range(5):
            for j in range(4):
                self.add(f"{i}-{j}", title=f"v1.{j}.0", feed=self.radar.sources[i]["url"])
        self.assess({f"{i}-{j}": 60 + 4 * i + j for i in range(5) for j in range(4)})
        selected = self.radar.select(self.radar.entries(), NOW.date())
        self.assertEqual(len(selected), 10)
        self.assertEqual([e["rank_score"] for e in selected], list(range(79, 69, -1)))

    def test_os_lock_is_released_and_blocks_second_writer(self):
        path = self.root / "test.lock"
        with collection_lock(path) as first:
            self.assertTrue(first)
            with collection_lock(path) as second:
                self.assertFalse(second)
        with collection_lock(path) as third:
            self.assertTrue(third)

    def test_digest_export_and_empty_day(self):
        self.add("today")
        self.assess()
        path = self.radar.export_digest(NOW.date())
        self.assertTrue(path.exists())
        self.assertIn("GPU scheduling architecture", path.read_text(encoding="utf-8"))
        self.assertIn("暂无", self.radar.digest(date(2020, 1, 1)))

    def test_bad_source_config_rejected(self):
        with self.assertRaises(ValueError):
            self.make_radar([source(url="file:///private")])

    def test_keyword_matching_does_not_match_dra_inside_word(self):
        result = classify("A dragon story", "", source(topics=[], priority=1))
        self.assertNotIn("GPU 与调度", result["topics"])


class WebTest(RadarFixture):
    def setUp(self):
        super().setUp()
        self.radar = self.make_radar([source(), source("versions", category="版本", stage="版本发布"),
                                      source("community", stage="社区文档变更"),
                                      source("domestic", ecosystem="国内生态", project="DomesticProject")])
        self.app = create_app(self.radar)
        self.app.testing = True
        self.client = self.app.test_client()
        self.web_clock = patch("radar.web.utcnow", return_value=NOW)
        self.web_clock.start()
        self.addCleanup(self.web_clock.stop)

    def csrf(self):
        self.client.get("/")
        with self.client.session_transaction() as session:
            return session["csrf"]

    def test_pages_and_navigation(self):
        self.add("today", title='<img src=x onerror="bad()">GPU architecture')
        for path in ("/", "/digest", "/sources", "/?q=GPU&days=30", "/digest.md", "/api/status", "/healthz"):
            with self.subTest(path=path):
                response = self.client.get(path, follow_redirects=True)
                self.assertEqual(response.status_code, 200)
        body = self.client.get("/").get_data(as_text=True)
        self.assertNotIn('href="/digest"', body)
        self.assertNotIn('研究简报', body)
        self.assertIn('导出榜单', body)
        self.assertIn('href="/"', body)
        self.assertNotIn('<img src=x', body)
        self.assertIn("frame-ancestors 'none'", self.client.get("/").headers["Content-Security-Policy"])

    def test_post_requires_csrf(self):
        with patch.object(self.radar, "start_collection") as start:
            self.assertEqual(self.client.post("/collect").status_code, 403)
            response = self.client.post("/collect", data={"csrf": self.csrf()})
            self.assertEqual(response.status_code, 303)
            start.assert_called_once()

    def test_collection_start_does_not_display_the_previous_runs_elapsed_time(self):
        self.radar.save_run({'started': (NOW - timedelta(hours=7)).isoformat(),
                             'finished': NOW.isoformat(), 'status': 'ok', 'phase': 'done'})
        self.radar.running.set()
        self.addCleanup(self.radar.running.clear)
        state = self.client.get('/api/status').json
        self.assertEqual(state['activity']['message'], '正在启动采集…')
        self.assertEqual(state['activity']['collect_label'], '正在启动采集…')

    def test_activity_distinguishes_collection_model_wait_and_completion(self):
        run = {'started': (NOW - timedelta(seconds=60)).isoformat(), 'finished': None, 'status': 'running',
               'phase': 'collect', 'ok': 2, 'failed': 1, 'total_sources': 4, 'current_source': '论文官网'}
        self.radar.save_run(run)
        self.radar.running.set()
        state = self.client.get('/api/status').json
        self.assertIn('3/4 个来源', state['activity']['message'])
        self.assertIn('论文官网', state['activity']['message'])
        self.assertEqual(state['activity']['collect_label'], '正在采集…')
        run['phase'] = 'evaluate'
        self.radar.save_run(run)
        self.radar.personalizer.running.set()
        self.radar.personalizer.progress = {'phase': 'request', 'processed': 10, 'total': 25,
                                           'batch_items': 10, 'attempt': 2, 'request_started': NOW.isoformat()}
        with patch('radar.personalization.utcnow', return_value=NOW):
            state = self.client.get('/api/status').json
        self.assertIn('来源采集已完成', state['activity']['message'])
        self.assertIn('AI 已评估 10/25 条', state['activity']['message'])
        self.assertIn('第 2/6 次尝试', state['activity']['message'])
        self.assertEqual(state['activity']['collect_label'], '正在评估…')
        active = BeautifulSoup(self.client.get('/').data, 'html.parser')
        self.assertFalse(active.select_one('#activity-status').has_attr('hidden'))
        self.radar.running.clear()
        self.radar.personalizer.running.clear()
        run.update(finished=NOW.isoformat(), phase='done', status='ok',
                   timings={'collect': 12, 'evaluate': 45, 'export': 3, 'total': 60})
        self.radar.save_run(run)
        page = BeautifulSoup(self.client.get('/').data, 'html.parser')
        self.assertIn('采集 12.0 秒', page.select_one('#activity-status').get_text())
        self.assertIn('AI 评估 45.0 秒', page.select_one('#activity-status').get_text())
        self.assertTrue(page.select_one('#activity-status').has_attr('hidden'))
        self.assertEqual(page.select_one('#collect-button').get_text(), '立即采集')

    def test_weekly_and_monthly_boards_share_cache_and_align_windows_and_exports(self):
        self.radar = self.make_radar([source('papers', category='论文', ecosystem='国内生态'),
                                      source('updates', ecosystem='国内生态')])
        self.client = create_app(self.radar).test_client()
        today = NOW.astimezone(self.radar.zone).replace(hour=0, minute=0, second=0, microsecond=0)
        week_start = today - timedelta(days=6)
        month_start = today - timedelta(days=29)
        dates = {'week-edge': week_start, 'week-outside': week_start - timedelta(seconds=1),
                 'month-edge': month_start, 'month-outside': month_start - timedelta(seconds=1)}
        for index, kind in enumerate(('paper', 'update')):
            for name, published in dates.items():
                self.add(f'{kind}-{name}', title=f'GPU {kind} architecture {name}',
                         published=published, feed=self.radar.sources[index]['url'])
        self.assess()
        token = self.csrf()
        for days, label, names in ((7, '周榜', ['week-edge']),
                                   (30, '月榜', ['week-edge', 'week-outside', 'month-edge'])):
            with self.subTest(days=days), patch('radar.personalization.requests.post') as post:
                page = BeautifulSoup(self.client.get(f'/?days={days}&ecosystem=国内生态').data, 'html.parser')
                tabs = page.select('[aria-label="时间范围"] a')
                self.assertEqual([tab.get_text() for tab in tabs], ['周榜', '月榜'])
                self.assertEqual(page.select_one('[aria-current=true]').get_text(), label)
                self.assertIn((week_start if days == 7 else month_start).strftime('%Y-%m-%d'), page.get_text())
                self.assertEqual(page.select_one('input[name=days]')['value'], str(days))
                exported = self.client.get(page.select_one('.export-ranking')['href']).get_data(as_text=True)
                self.assertIn(f'研究热榜 · {label}', exported)
                for board, kind in (('papers', 'paper'), ('updates', 'update')):
                    tab = page.select_one(f'.board-navigation a[href$="board={board}"]')
                    selected = BeautifulSoup(self.client.get(tab['href']).data, 'html.parser')
                    urls = [a['href'] for a in selected.select(f'[data-board={board}] h3 a')]
                    self.assertEqual(urls, [f'https://example.org/{kind}-{name}' for name in names])
                    for name in names:
                        self.assertIn(f'https://example.org/{kind}-{name}', exported)
                self.assertNotIn('example.org/paper-month-outside', exported)
                self.assertNotIn('example.org/update-month-outside', exported)
                with patch.object(self.radar.personalizer, 'start') as start:
                    response = self.client.post('/personalization/run', data={
                        'csrf': token, 'days': days, 'ecosystem': '国内生态', 'return_to': 'ranking'})
                    self.assertEqual(response.status_code, 303)
                    start.assert_called_once_with(retry_failed=False, days=days, ecosystem='国内生态', paper_scope='first')
                post.assert_not_called()
        self.assertIn('研究热榜 · 周榜', self.client.get('/digest.md').get_data(as_text=True))
        for path in ('/', '/?days=1', '/?days=0', '/digest?days=1'):
            page = BeautifulSoup(self.client.get(path, follow_redirects=True).data, 'html.parser')
            self.assertEqual(page.select_one('[aria-current=true]').get_text(), '周榜')
        feed = BeautifulSoup(self.client.get('/?view=all&days=1').data, 'html.parser')
        self.assertEqual(feed.select_one('select[name=days] option[selected]')['value'], '1')

    def test_read_save_and_reject_external_redirect(self):
        self.add("one")
        token = self.csrf()
        for action in ("read", "save"):
            response = self.client.post("/entry", data={"csrf": token, "feed_url": self.radar.sources[0]["url"],
                "id": "one", "action": action, "value": "1", "next": "https://evil.example/"})
            self.assertEqual(response.status_code, 303)
            self.assertEqual(response.headers["Location"], "/")
        item = self.radar.entries()[0]
        self.assertTrue(item["read"])
        self.assertTrue(item["important"])
        self.assertIn("GPU scheduling", self.client.get("/?saved=1&days=0").get_data(as_text=True))

    def test_bad_export_parameters(self):
        self.assertEqual(self.client.get("/digest.md?date=not-a-date").status_code, 400)
        self.assertEqual(self.client.get("/digest.md?days=999").status_code, 400)

    def test_home_shows_ranked_list_and_directions_stay_in_browse(self):
        for i in range(20):
            self.add(f"article-{i}", title=f"GPU inference design {i}")
        self.add("sandbox", title="Agent sandbox warm pool design")
        self.assess()
        soup = BeautifulSoup(self.client.get("/").data, "html.parser")
        self.assertIsNone(soup.select_one('.topic-explore'))
        browse = BeautifulSoup(self.client.get('/?view=all').data, 'html.parser')
        links = browse.select('nav[aria-label="研究方向"] a')
        self.assertEqual([link.get_text() for link in links], [
            '全部方向', 'Agent 执行环境与资源管理', 'Agent 长任务与故障恢复', 'Agent 网关与多租户治理',
        ])
        self.assertTrue(links[0].has_attr('aria-current'))
        ranked = soup.select(".hot-item")
        self.assertTrue(ranked)
        self.assertLessEqual(len(ranked), 10)
        self.assertEqual([int(e["data-rank"]) for e in ranked], list(range(1, len(ranked) + 1)))
        self.assertTrue(all(e.select_one(".ai-score") for e in ranked))
        self.assertFalse(soup.select("article.card"))
        for link, count in zip(links[1:], (1, 0, 0), strict=True):
            response = self.client.get(link["href"])
            self.assertEqual(response.status_code, 200)
            detail = BeautifulSoup(response.data, "html.parser")
            heading = detail.select_one(".list-heading").get_text(strip=True)
            self.assertEqual(heading, f"筛选结果 · {count} 条")
            self.assertEqual(detail.select_one('form.filters input[name=direction]')['value'], link.get_text())
            self.assertEqual(detail.select_one('nav[aria-label="资讯范围"] [aria-current]').get_text(), '我的方向')
            self.assertEqual(detail.select_one('nav[aria-label="研究方向"] [aria-current]').get_text(), link.get_text())
        active = BeautifulSoup(self.client.get(links[1]['href'] + '&q=warm+pool&type=article').data, 'html.parser')
        self.assertEqual(len(active.select('article.card')), 1)
        self.assertEqual(active.select_one('nav[aria-label="资讯范围"] [aria-current]').get_text(), '我的方向')
        for label in ('全部资讯', '收藏'):
            link = next(a for a in active.select('nav[aria-label="资讯范围"] a') if a.get_text() == label)
            other = BeautifulSoup(self.client.get(link['href']).data, 'html.parser')
            self.assertIsNone(other.select_one('nav[aria-label="研究方向"]'))
            self.assertEqual(other.select_one('nav[aria-label="资讯范围"] [aria-current]').get_text(), label)
        config = self.radar.personalizer.load()
        config['profile']['topics'] = ['Agent 长任务与故障恢复']
        self.radar.personalizer.save(**config)
        updated = BeautifulSoup(self.client.get("/?board=models").data, "html.parser")
        self.assertIsNone(updated.select_one('.topic-explore'))
        browse = BeautifulSoup(self.client.get('/?view=all').data, 'html.parser')
        self.assertEqual([link.get_text() for link in browse.select('nav[aria-label="研究方向"] a')], ['全部方向', *config['profile']['topics']])

    def test_compact_home_preserves_recommendations_and_collapses_operational_details(self):
        self.radar.config['paper_library'] = True
        self.add('recommended')
        self.assess()
        with self.radar.reader() as reader:
            self.radar.set_health(reader, self.radar.sources[0], error='Timed out')
        with patch('radar.personalization.requests.post') as model:
            page = BeautifulSoup(self.client.get('/').data, 'html.parser')
            model.assert_not_called()
        self.assertEqual(len(page.select('#updates .hot-item')), 1)
        self.assertIsNone(page.select_one('#models'))
        self.assertEqual([a['href'] for a in page.select('.board-navigation a')], ['/?board=updates', '/?board=models'])
        self.assertIsNone(page.select_one('.personal-banner'))
        self.assertIsNone(page.select_one('.notice.warning'))
        self.assertTrue(page.select_one('#activity-status').has_attr('hidden'))
        for details in ('.ranking-rules', '.source-status-details', '.hot-detail'):
            self.assertFalse(page.select_one(details).has_attr('open'))
        self.assertIn('1 个失败', page.select_one('.source-status-details').get_text())
        self.assertTrue(page.select_one('.hot-takeaway').get_text(strip=True))
        self.assertTrue(page.select_one('.hot-relevance').get_text(strip=True))
        for action in ('read', 'save'):
            self.assertIsNotNone(page.select_one(f'.hot-detail input[name=action][value={action}]'))
        for path in ('/conferences', '/papers'):
            links = page.select(f'a[href="{path}"]')
            self.assertEqual(len(links), 1)
            self.assertIsNotNone(links[0].find_parent('nav', attrs={'id': 'workspace-links'}))
        self.assertNotIn('今日尝试', page.get_text())

    def test_paper_and_other_boards_rank_independently_before_top_ten_limit(self):
        self.radar = self.make_radar([source('papers', category='论文', stage='预印本'), source(),
                                      source('official', category='上游'), source('release', category='版本', stage='版本发布'),
                                      source('proposal', kind='github_search', category='上游', stage='提案讨论')])
        self.client = create_app(self.radar).test_client()
        scores = {}
        for i in range(12):
            self.add(f'paper-{i}', title=f'GPU research paper architecture {i}', feed=self.radar.sources[0]['url'])
            scores[f'paper-{i}'] = 99 - i
        for i in range(8):
            self.add(f'blog-{i}', title=f'GPU engineering blog architecture {i}', feed=self.radar.sources[1]['url'])
            scores[f'blog-{i}'] = 80 - i
        for index, id, title, score in [(2, 'official', 'Kubernetes official scheduling design', 85),
                                        (3, 'release', 'v1.0.0', 84),
                                        (4, 'proposal', 'KEP GPU device proposal', 83)]:
            self.add(id, title=title, feed=self.radar.sources[index]['url'], updated=NOW if id == 'proposal' else None)
            scores[id] = score
        self.assess(scores)
        with patch('radar.personalization.requests.post') as post:
            page = BeautifulSoup(self.client.get('/').data, 'html.parser')
            exported = self.client.get('/digest.md?days=7').get_data(as_text=True)
            post.assert_not_called()
        self.assertEqual(len(page.select('.hot-board')), 1)
        self.assertEqual(len(page.select('.board-navigation a')), 3)
        expected = {'papers': [f'paper-{i}' for i in range(10)],
                    'updates': ['official', 'release', 'proposal'] + [f'blog-{i}' for i in range(7)]}
        sections = exported.split('## 论文榜\n', 1)[1].split('## 技术与开源动态榜\n', 1)
        for position, (board_id, ids) in enumerate(expected.items()):
            tab = BeautifulSoup(self.client.get(f'/?board={board_id}').data, 'html.parser')
            board, = tab.select('.hot-board')
            self.assertEqual(board['data-board'], board_id)
            rows = board.select('.hot-item')
            self.assertEqual([int(row['data-rank']) for row in rows], list(range(1, 11)))
            urls = [row.select_one('h3 a')['href'] for row in rows]
            self.assertEqual(urls, [f'https://example.org/{id}' for id in ids])
            self.assertEqual(re.findall(r'^### \d+\. .*?\(<([^>]+)>\)', sections[position], re.M), urls)

    def test_both_boards_preserve_date_and_ecosystem_filters(self):
        self.radar = self.make_radar([source('papers', category='论文', ecosystem='国内生态'),
                                      source('updates', ecosystem='国内生态'), source('other')])
        self.client = create_app(self.radar).test_client()
        for index, kind in enumerate(('paper', 'update')):
            for age in (0, 10):
                self.add(f'{kind}-{age}', title=f'GPU {kind} architecture from day {age}',
                         feed=self.radar.sources[index]['url'], published=NOW - timedelta(days=age))
        self.add('outside', title='GPU external architecture', feed=self.radar.sources[2]['url'])
        self.assess()
        for days, ages in ((1, (0,)), (7, (0,)), (30, (0, 10))):
            with self.subTest(days=days):
                page = BeautifulSoup(self.client.get(f'/?days={days}&ecosystem=国内生态').data, 'html.parser')
                for board_id, kind in (('papers', 'paper'), ('updates', 'update')):
                    tab = page.select_one(f'.board-navigation a[href$="board={board_id}"]')
                    selected = BeautifulSoup(self.client.get(tab['href']).data, 'html.parser')
                    urls = [a['href'] for a in selected.select(f'[data-board={board_id}] h3 a')]
                    self.assertEqual(urls, [f'https://example.org/{kind}-{age}' for age in ages])
                exported = self.client.get(page.select_one('.export-ranking')['href']).get_data(as_text=True)
                self.assertNotIn('example.org/outside', exported)
                self.assertIn('## 论文榜', exported)
                self.assertIn('## 技术与开源动态榜', exported)

    def test_empty_paper_board_does_not_hide_other_recommendations(self):
        self.add('blog', title='GPU engineering architecture')
        self.assess()
        page = BeautifulSoup(self.client.get('/').data, 'html.parser')
        self.assertEqual(len(page.select('[data-board=updates] .hot-item')), 1)
        papers = BeautifulSoup(self.client.get('/?board=papers').data, 'html.parser')
        self.assertTrue(papers.select_one('[data-board=papers] .hot-empty'))
        self.assertIsNone(papers.select_one('[data-board=updates]'))

    def test_focus_hides_versions_and_community_without_removing_them(self):
        self.add("article", title="GPU research architecture")
        self.add("release", title="v1.0.0", feed=self.radar.sources[1]["url"])
        self.add("community", title="SIG scheduling document change", feed=self.radar.sources[2]["url"])
        focus = BeautifulSoup(self.client.get("/?view=all&scope=focus").data, "html.parser")
        self.assertEqual(len(focus.select("article.card")), 1)
        all_items = BeautifulSoup(self.client.get("/?view=all&scope=all").data, "html.parser")
        self.assertEqual(len(all_items.select("article.card")), 3)
        releases = BeautifulSoup(self.client.get("/?view=all&type=release&scope=focus").data, "html.parser")
        self.assertEqual(len(releases.select("article.card")), 1)
        self.assertIn("v1.0.0", releases.select_one("article.card h2").get_text())
        self.assertEqual(len(self.radar.entries()), 3)

    def test_unread_filter_and_saved_versions(self):
        self.add("read", title="GPU architecture already read")
        self.add("unread", title="GPU architecture to read")
        self.add("release", title="v2.0.0", feed=self.radar.sources[1]["url"])
        with self.radar.reader() as reader:
            reader.set_entry_read((self.radar.sources[0]["url"], "read"), True)
            reader.set_entry_important((self.radar.sources[1]["url"], "release"), True)
        soup = BeautifulSoup(self.client.get("/?view=all&unread=1").data, "html.parser")
        titles = [a.get_text() for a in soup.select("article.card h2")]
        self.assertEqual(len(titles), 1)
        self.assertIn("to read", titles[0])
        saved = BeautifulSoup(self.client.get("/?saved=1&days=0").data, "html.parser")
        self.assertEqual(len(saved.select("article.card")), 1)
        self.assertIn("v2.0.0", saved.select_one("article.card h2").get_text())

    def test_browse_paginates_by_twelve_and_preserves_filters(self):
        for i in range(15):
            self.add(f"item-{i}", title=f"GPU architecture number {i}")
        soup = BeautifulSoup(self.client.get("/?view=all&scope=all&unread=1&type=article&days=30").data, "html.parser")
        self.assertEqual(len(soup.select("article.card")), 12)
        next_page = soup.select_one(".pagination a")["href"]
        self.assertIn("scope=all", next_page)
        self.assertIn("unread=1", next_page)
        self.assertIn("type=article", next_page)
        second = BeautifulSoup(self.client.get(next_page).data, "html.parser")
        self.assertEqual(len(second.select("article.card")), 3)
        self.assertFalse(second.select_one(".entry-details").has_attr("open"))

    def test_legacy_digest_redirects_to_the_single_ranking_entry(self):
        response = self.client.get("/digest?days=30&ecosystem=国内生态")
        self.assertEqual(response.status_code, 302)
        soup = BeautifulSoup(self.client.get(response.location).data, "html.parser")
        self.assertTrue(soup.select_one(".hot-board"))
        self.assertEqual(soup.select_one('input[name="days"]')["value"], "30")
        self.assertEqual(soup.select_one('input[name="ecosystem"]')["value"], "国内生态")
        default = BeautifulSoup(self.client.get("/digest", follow_redirects=True).data, "html.parser")
        self.assertEqual(default.select_one('input[name="days"]')["value"], "7")

    def test_domestic_filter_is_preserved_in_rank_drilldowns_and_list_form(self):
        self.add("domestic", title="Agent sandbox domestic architecture", feed=self.radar.sources[3]["url"])
        self.add("other", title="Agent sandbox international architecture")
        self.assess()
        home = BeautifulSoup(self.client.get("/?ecosystem=国内生态&days=30").data, "html.parser")
        titles = [e.get_text() for e in home.select(".hot-body h3")]
        self.assertEqual(len(titles), 1)
        self.assertIn("domestic", titles[0])
        browse = BeautifulSoup(self.client.get(home.select_one('.hot-board-subheading a')['href']).data, "html.parser")
        mine = next(a for a in browse.select('nav[aria-label="资讯范围"] a') if a.get_text() == '我的方向')
        browse = BeautifulSoup(self.client.get(mine['href']).data, 'html.parser')
        link = browse.select('nav[aria-label="研究方向"] a')[1]
        self.assertEqual(link.get_text(), 'Agent 执行环境与资源管理')
        detail = BeautifulSoup(self.client.get(link["href"]).data, "html.parser")
        self.assertEqual(len(detail.select("article.card")), 1)
        self.assertEqual(detail.select_one('select[name="ecosystem"] option[selected]')["value"], "国内生态")
        self.assertIn("domestic", detail.select_one("article.card h2").get_text())

    def test_domestic_origin_survives_cross_source_dedup(self):
        self.add("one", link="https://example.org/same")
        self.add("two", feed=self.radar.sources[3]["url"], link="https://example.org/same?utm_source=cncf")
        self.assess()
        items = self.radar.entries()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["ecosystems"], ["国内生态"])
        soup = BeautifulSoup(self.client.get("/?ecosystem=国内生态").data, "html.parser")
        self.assertEqual(len(soup.select(".hot-item")), 1)

    def test_export_matches_domestic_board_order_and_excludes_pending_entries(self):
        feed = self.radar.sources[3]["url"]
        for name in ("high", "low"):
            self.add(name, title=f"GPU architecture {name}", feed=feed)
        self.add("other", title="GPU routing other")
        self.assess({"high": 96, "low": 55, "other": 99})
        self.add("pending", title="GPU pending design", feed=feed)
        with patch("radar.personalization.requests.post") as post:
            soup = BeautifulSoup(self.client.get("/?days=7&ecosystem=国内生态").data, "html.parser")
            urls = [e["href"] for e in soup.select(".hot-body h3 a")]
            exported = self.client.get(soup.select_one(".export-ranking")["href"]).get_data(as_text=True)
            post.assert_not_called()
        self.assertEqual(urls, ["https://example.org/high", "https://example.org/low"])
        self.assertLess(exported.index("example.org/high"), exported.index("example.org/low"))
        self.assertNotIn("example.org/pending", exported)
        self.assertNotIn("example.org/other", exported)
        self.assertIn("待评估 1 条", soup.get_text())

    def test_without_assessments_hotlist_waits_and_full_feed_is_preserved(self):
        self.add("unassessed")
        soup = BeautifulSoup(self.client.get("/").data, "html.parser")
        self.assertFalse(soup.select(".hot-item"))
        self.assertIn("待评估 1 条", soup.get_text())
        self.assertIn("配置模型", soup.get_text())
        self.assertTrue(soup.select_one('.ranking-update button').has_attr('disabled'))
        feed = BeautifulSoup(self.client.get("/?view=all&scope=all").data, "html.parser")
        self.assertEqual(len(feed.select("article.card")), 1)

    def test_hotlist_allows_more_items_but_still_enforces_tokens(self):
        self.add('evaluated')
        self.assess()
        with self.radar.personalizer.db() as db:
            row = db.execute('SELECT key,result FROM cache').fetchone()
            result = json.loads(row['result'])
            result.update(confidence='low', decision='uncertain')
            db.execute('UPDATE cache SET result=? WHERE key=?', (json.dumps(result), row['key']))
        self.add('pending', title='GPU inference architecture awaiting assessment')
        status = self.radar.personalizer.status()
        status.update(items=500, charged=50172, daily_tokens=1000000)
        with patch.object(self.radar.personalizer, 'status', return_value=status):
            page = BeautifulSoup(self.client.get('/').data, 'html.parser')
        text = page.get_text()
        self.assertIn('已评估 1 条', text)
        self.assertIn('待评估 1 条', text)
        self.assertIn('证据不足 1 条', page.select_one('.source-status-details').get_text())
        self.assertNotIn('今日尝试', text)
        self.assertNotIn('条数已达', text)
        self.assertFalse(page.select_one('.ranking-update button').has_attr('disabled'))
        status['charged'] = status['daily_tokens']
        with patch.object(self.radar.personalizer, 'status', return_value=status):
            page = BeautifulSoup(self.client.get('/').data, 'html.parser')
        self.assertTrue(page.select_one('.ranking-update button').has_attr('disabled'))
        profile = BeautifulSoup(self.client.get('/personalization').data, 'html.parser')
        self.assertIsNone(profile.select_one('input[name=daily_items]'))

    def test_update_ranking_preserves_range_and_validates_input(self):
        token = self.csrf()
        data = {"csrf": token, "return_to": "ranking", "days": "30", "ecosystem": "国内生态"}
        with patch.object(self.radar.personalizer, "start") as start:
            response = self.client.post("/personalization/run", data=data)
            self.assertEqual(response.status_code, 303)
            start.assert_called_once_with(retry_failed=False, days=30, ecosystem="国内生态", paper_scope="first")
            self.assertIn("days=30", response.location)
        data["days"] = "invalid"
        with patch.object(self.radar.personalizer, "start") as start:
            self.assertEqual(self.client.post("/personalization/run", data=data).status_code, 400)
            start.assert_not_called()


if __name__ == "__main__":
    unittest.main()
