from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import threading
from unittest.mock import patch

from radar.entry_cache import EntryCache
from radar.web import create_app
from test_radar import NOW, RadarFixture, source


class EntryCacheTest(RadarFixture):
    def test_repeated_reads_and_restart_reuse_processed_rows_without_shared_mutation(self):
        self.add('one')
        expected = self.radar.entries()
        expected[0]['sources'].append('request-only')
        with patch('radar.core.classify', side_effect=AssertionError('reclassified')):
            fresh = self.radar.entries()
            self.assertNotIn('request-only', fresh[0]['sources'])
            self.radar.entry_cache = EntryCache(self.radar)
            self.assertEqual(self.radar.entries(), fresh)

    def test_changes_reprocess_only_changed_rows_and_reflect_read_and_delete(self):
        self.add('one')
        self.add('two', title='Another GPU architecture')
        self.radar.entries()
        original = self.radar.entry_record
        with patch.object(self.radar, 'entry_record', wraps=original) as build:
            with self.radar.reader() as reader:
                ref = (self.radar.sources[0]['url'], 'one')
                reader.set_entry_read(ref, True)
                reader.set_entry_important(ref, True)
            one = next(e for e in self.radar.entries() if e['id'] == 'one')
            self.assertTrue(one['read'] and one['important'])
            build.assert_not_called()
            with self.radar.reader() as reader:
                reader.set_tag(ref, 'radar.stage', 'changed-stage')
            one = next(e for e in self.radar.entries() if e['id'] == 'one')
            self.assertEqual(one['stage'], 'changed-stage')
            self.assertEqual(build.call_count, 1)
            build.reset_mock()
            with self.radar.reader() as reader:
                reader.add_entry({'feed_url': ref[0], 'id': 'one', 'title': 'Changed GPU title',
                                  'link': 'https://example.org/one', 'summary': 'new content',
                                  'published': NOW}, overwrite=True)
            self.assertEqual(next(e for e in self.radar.entries() if e['id'] == 'one')['title'], 'Changed GPU title')
            self.assertEqual(build.call_count, 1)
            with self.radar.reader() as reader:
                reader.delete_entry(ref)
            self.assertEqual([e['id'] for e in self.radar.entries()], ['two'])

    def test_profile_model_and_new_ai_results_refresh_without_reclassifying(self):
        self.add('one')
        self.assess()
        self.assertIsNotNone(self.radar.entries()[0]['ai'])
        with patch('radar.core.classify', side_effect=AssertionError('reclassified')):
            config = self.radar.personalizer.load()
            config['profile']['goal'] += ' changed'
            self.radar.personalizer.save(**config)
            self.assertIsNone(self.radar.entries(stale_ok=True)[0]['ai'])
            self.assess()
            self.assertIsNotNone(self.radar.entries()[0]['ai'])
            config['settings']['model'] = 'new-model'
            self.radar.personalizer.save(**config)
            self.assertIsNone(self.radar.entries(stale_ok=True)[0]['ai'])

    def test_disabled_source_and_cross_source_duplicate_evidence_remain_correct(self):
        self.radar = self.make_radar([source(), source('other')])
        self.add('one')
        self.radar.entries()
        self.add('two', feed=self.radar.sources[1]['url'], link='https://example.org/one')
        with self.radar.reader() as reader:
            reader.set_entry_important((self.radar.sources[1]['url'], 'two'), True)
        items = self.radar.entries()
        self.assertEqual(len(items), 1)
        self.assertEqual(len(items[0]['refs']), 2)
        self.assertTrue(items[0]['important'])
        self.radar.sources[1]['enabled'] = False
        items = self.radar.entries()
        self.assertEqual(items[0]['sources'], ['main'])
        self.assertFalse(items[0]['important'])

    def test_concurrent_cache_misses_build_once_and_keep_copies_independent(self):
        self.add('one')
        original = self.radar.entry_record
        with patch.object(self.radar, 'entry_record', wraps=original) as build:
            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(lambda _: self.radar.entries(), range(4)))
            self.assertEqual(build.call_count, 1)
            results[0][0]['topics'].clear()
            self.assertTrue(results[1][0]['topics'])

    def test_stale_reads_return_ready_snapshot_while_one_background_refresh_runs(self):
        self.add('one')
        self.radar.entries()
        self.add('two', title='new arrival')
        release, entered, finished = threading.Event(), threading.Event(), threading.Event()
        original = self.radar.entry_cache.rebuild
        def delayed(key):
            entered.set()
            release.wait(5)
            try:
                original(key)
            finally:
                finished.set()
        try:
            with patch.object(self.radar.entry_cache, 'rebuild', side_effect=delayed) as build:
                self.assertEqual(len(self.radar.entries(stale_ok=True)), 1)
                self.assertTrue(entered.wait(2))
                self.assertEqual(len(self.radar.entries(stale_ok=True)), 1)
                self.assertEqual(build.call_count, 1)
                release.set()
                self.assertTrue(finished.wait(5))
                self.assertEqual(len(self.radar.entries()), 2)
        finally:
            release.set()
            finished.wait(5)

    def test_profile_page_loads_before_stats_and_preview_never_calls_model(self):
        self.add('one')
        client = create_app(self.radar).test_client()
        with patch.object(self.radar, 'entries', side_effect=AssertionError('blocking page')):
            self.assertEqual(client.get('/personalization').status_code, 200)
        with patch('radar.personalization.requests.post') as post:
            preview = client.get('/api/personalization-preview')
            self.assertEqual(preview.status_code, 200)
            self.assertEqual(preview.json['eligible'], 1)
            self.assertEqual(preview.json['pending'], 1)
            self.assertIn('no-store', preview.headers['Cache-Control'])
            post.assert_not_called()

    def test_week_window_is_recomputed_on_day_rollover(self):
        self.add('edge', published=NOW - timedelta(days=6))
        self.assess()
        self.assertEqual(len(self.radar.select(self.radar.entries(), days=7)), 1)
        with patch('radar.core.utcnow', return_value=NOW + timedelta(days=1)):
            self.assertEqual(self.radar.select(self.radar.entries(), days=7), [])
