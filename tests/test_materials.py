import json
from datetime import datetime, timezone
from unittest.mock import patch

from pypdf import PdfWriter

from radar.materials import checked_folder, export_sources, folder_parts, migrate_legacy
import test_paper_library as fixtures
from test_paper_library import conference, journal
from test_radar import NOW, RadarFixture, source


class MaterialStorageTest(RadarFixture):
    def test_unchanged_raw_materials_are_not_rewritten(self):
        self.add('one')
        export_sources(self.radar)
        files = list(self.radar.materials_root.rglob('raw.*'))
        stamps = {p: p.stat().st_mtime_ns for p in files}
        self.assertEqual(len(files), 2)
        export_sources(self.radar)
        self.assertEqual({p:p.stat().st_mtime_ns for p in files}, stamps)
        self.add('two')
        export_sources(self.radar)
        self.assertEqual(json.loads(next(p for p in files if p.suffix == '.json').read_text(encoding='utf-8'))['count'], 2)

    def test_frontier_cutoff_preserves_october_boundary_papers_and_database(self):
        self.radar = self.make_radar([source('blog'), journal(), conference()])
        self.radar.config['frontier_archive_since'] = '2026-10-01'
        old = datetime(2026, 9, 30, 15, 59, tzinfo=timezone.utc)
        boundary = datetime(2026, 9, 30, 16, tzinfo=timezone.utc)
        self.add('old', feed=self.radar.sources[0]['url'], published=old)
        self.add('boundary', feed=self.radar.sources[0]['url'], published=boundary)
        self.add('paper', feed=self.radar.sources[1]['url'], published=old)
        self.add('conference', feed=self.radar.sources[2]['url'], published=old)
        result = export_sources(self.radar)
        self.assertEqual(result['entries'], 3)
        root = self.radar.materials_root
        self.assertFalse((root / 'frontier/blog/2026/2026-09').exists())
        raw = json.loads((root / 'frontier/blog/2026/2026-10/raw.json').read_text(encoding='utf-8'))
        self.assertEqual([e['id'] for e in raw['entries']], ['boundary'])
        with self.radar.reader() as reader:
            self.assertEqual(len(list(reader.get_entries())), 4)
        export_sources(self.radar)
        self.assertFalse((root / 'frontier/blog/2026/2026-09').exists())

    def test_invalid_frontier_cutoff_rejected(self):
        self.radar = self.make_radar([source('blog')])
        path = self.radar.config_path
        config = json.loads(path.read_text(encoding='utf-8'))
        from radar.core import Radar
        for value in ('2026-13-01', '2026-10-32', '2026-1-01', 20261001, None):
            with self.subTest(value=value):
                path.write_text(json.dumps({**config, 'frontier_archive_since': value}), encoding='utf-8')
                with self.assertRaises(ValueError):
                    Radar(self.radar.data_dir, path)

    def test_migrate_preserves_pdfs_bibtex_and_preflights_conflicts(self):
        legacy = self.root / 'manual_papers'
        files = {
            'conferences/2026/OSDI/papers.md': b'# Original',
            'conferences/2026/OSDI/original.bib': b'@article{}',
            'journals/TPDS/2026/v37-i11/paper.pdf': b'%PDF-original',
            'arxiv/2026/arxiv/week-2026-11-02/papers.md': b'# Preprint',
            'README.md': b'Original instructions',
        }
        for relative, content in files.items():
            path = legacy / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        root = self.root / 'materials'
        conflict = root / 'papers/TPDS/2026/v37-i11/paper.pdf'
        conflict.parent.mkdir(parents=True)
        conflict.write_bytes(b'existing')
        with self.assertRaises(ValueError):
            migrate_legacy(self.root, root)
        self.assertTrue((legacy / next(iter(files))).exists())
        conflict.unlink()
        migrate_legacy(self.root, root)
        self.assertFalse(legacy.exists())
        self.assertEqual((root / 'conferences/OSDI/2026/original.bib').read_bytes(), b'@article{}')
        self.assertEqual(conflict.read_bytes(), b'%PDF-original')
        self.assertTrue((root / 'papers/arxiv/2026/week-2026-11-02/papers.md').exists())
        migrate_legacy(self.root, root)

    def test_raw_export_has_all_entries_full_content_dates_and_metadata(self):
        self.radar = self.make_radar([source('blog'), journal(), conference()])
        body = '<p>Long original text</p>' * 200
        self.add('old', feed=self.radar.sources[0]['url'], summary=body)
        self.add('paper', feed=self.radar.sources[1]['url'], summary='')
        self.add('conference', feed=self.radar.sources[2]['url'])
        with self.radar.reader() as reader:
            reader.set_tag((self.radar.sources[1]['url'], 'paper'), 'radar.paper',
                           {'year': 2026, 'volume': '37', 'issue': '11', 'doi': '10.1234/one'})
        result = export_sources(self.radar)
        self.assertEqual(result['entries'], 3)
        raw = json.loads((self.radar.materials_root / 'frontier/blog/2026/2026-11/raw.json').read_text(encoding='utf-8'))
        self.assertEqual(raw['entries'][0]['summary'], body)
        self.assertTrue(raw['entries'][0]['published'])
        raw = json.loads((self.radar.materials_root / 'papers/TPDS/2026/v37-i11/raw.json').read_text(encoding='utf-8'))
        self.assertEqual(raw['entries'][0]['paper']['doi'], '10.1234/one')
        self.assertEqual(raw['entries'][0]['summary'], '')
        self.assertTrue((self.radar.materials_root / 'conferences/OSDI/2026/raw.md').exists())
        self.assertNotIn('api_key', json.dumps(raw))
        with self.assertRaises(ValueError):
            checked_folder(self.radar.materials_root, '../outside')
        with self.assertRaises(ValueError):
            folder_parts({'kind': 'conference', 'venue': '../escape'}, 2026)

    def test_chinese_material_folders_migrate_to_english_without_losing_files(self):
        old = self.root / '资料'
        paths = {'会议论文/OSDI/2026/papers.md': 'conferences/OSDI/2026/papers.md',
                 '普通论文/TOCS/2026/v44-i3/paper.pdf': 'papers/TOCS/2026/v44-i3/paper.pdf',
                 '前沿资料/blog/2026/2026-11/raw.json': 'frontier/blog/2026/2026-11/raw.json',
                 '会议论文/_历史记录/README.md': 'conferences/_history/README.md',
                 'README.md': 'README.md'}
        for relative in paths:
            path = old / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(relative.encode('utf-8'))
        migrate_legacy(self.root, self.radar.materials_root)
        self.assertFalse(old.exists())
        for relative, destination in paths.items():
            self.assertEqual((self.radar.materials_root / destination).read_bytes(), relative.encode('utf-8'))
        self.assertTrue(all(p.name.isascii() for p in self.radar.materials_root.rglob('*') if p.is_dir()))


class PdfSupplementTest(RadarFixture):
    setup_sources = fixtures.PaperLibraryTest.setup_sources
    add_paper = fixtures.PaperLibraryTest.add_paper
    catalogue = fixtures.PaperLibraryTest.catalogue

    def setUp(self):
        super().setUp()
        clock = patch('radar.paper_library.utcnow', return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)
    def write_pdf(self, folder, title, body):
        from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
        # A tiny real PDF keeps extraction tests independent of network and a model.
        writer = PdfWriter()
        page = writer.add_blank_page(width=612, height=792)
        font = DictionaryObject({NameObject('/Type'): NameObject('/Font'),
                                 NameObject('/Subtype'): NameObject('/Type1'),
                                 NameObject('/BaseFont'): NameObject('/Helvetica')})
        page[NameObject('/Resources')] = DictionaryObject({NameObject('/Font'): DictionaryObject({
            NameObject('/F1'): writer._add_object(font)})})
        stream = DecodedStreamObject()
        text = '\n'.join('(' + line.replace('\\', '\\\\').replace('(', '\\(').replace(')', '\\)') + ') Tj T*'
                         for line in body.splitlines())
        stream.set_data(('BT /F1 10 Tf 10 750 Td 12 TL\n' + text + '\nET').encode('ascii'))
        page[NameObject('/Contents')] = writer._add_object(stream)
        writer.add_metadata({'/Title': title})
        path = folder / 'supplement.pdf'
        folder.mkdir(parents=True, exist_ok=True)
        writer.write(path)
        return path

    def test_pdf_import_fills_by_doi_skips_generated_files_and_reuses_evaluations(self):
        self.setup_sources([conference()])
        self.add_paper(summary='')
        with self.radar.reader() as reader:
            reader.set_tag((self.radar.sources[0]['url'], 'one'), 'radar.paper', {'doi': '10.1234/missing'})
        self.catalogue()
        batch = self.lib.capture('conferences')
        folder = self.lib.materials_root / batch['groups'][0]['folder']
        summary = 'We study GPU sharing and propose an isolation mechanism for inference workloads. ' * 3
        self.write_pdf(folder, 'A systems paper one', 'A systems paper one\nAbstract: ' + summary +
                       '\nIndex Terms: GPU scheduling\nDigital Object Identifier 10.1234/missing')
        with patch('radar.personalization.requests.post') as model:
            updated = self.lib.import_manual(batch['id'])
            model.assert_not_called()
        self.assertEqual(updated['status'], 'ready')
        self.assertEqual(updated['groups'][0]['import_stats']['filled'], 1)
        self.assertEqual(updated['groups'][0]['count'], 1)
        self.assertEqual(updated['papers'][0]['summary'], summary.strip())
        self.assertEqual(self.lib.import_manual(batch['id'])['papers'], updated['papers'])
        self.assertTrue((folder / 'pdf-extracted.md').exists())
        self.assertTrue((folder / 'pdf-report.md').exists())
        self.assertTrue((folder / 'collected.md').exists())
        self.assertFalse(updated['groups'][0]['errors'])

    def test_pdf_without_abstract_does_not_invent_or_import_body(self):
        self.setup_sources([conference()])
        self.add_paper(summary='')
        self.catalogue()
        batch = self.lib.capture('conferences')
        folder = self.lib.materials_root / batch['groups'][0]['folder']
        pdf = self.write_pdf(folder, 'A systems paper one', 'A systems paper one\nThis is an editorial without an abstract.')
        updated = self.lib.import_manual(batch['id'])
        self.assertEqual(updated['status'], 'waiting')
        self.assertEqual(len(updated['groups'][0]['missing']), 1)
        self.assertIn('独立', updated['groups'][0]['errors'][0])
        self.assertFalse((folder / 'pdf-extracted.md').exists())
        self.assertTrue(pdf.exists())

    def test_pdf_title_and_doi_disagreement_cannot_fill_another_paper(self):
        self.setup_sources([conference()])
        self.add_paper(summary='')
        with self.radar.reader() as reader:
            reader.set_tag((self.radar.sources[0]['url'], 'one'), 'radar.paper', {'doi': '10.1234/missing'})
        self.catalogue()
        batch = self.lib.capture('conferences')
        folder = self.lib.materials_root / batch['groups'][0]['folder']
        self.write_pdf(folder, 'An unrelated editorial', 'An unrelated editorial\nDigital Object Identifier 10.1234/missing\n'
                       'Abstract: ' + 'This belongs to a different document. ' * 8 + '\nKeywords: other')
        updated = self.lib.import_manual(batch['id'])
        self.assertEqual(len(updated['groups'][0]['missing']), 1)
        self.assertTrue(updated['groups'][0]['errors'])
        self.assertFalse(updated['papers'][0]['summary'])

    def test_old_published_paths_map_to_new_locations_without_changing_cache_inputs(self):
        self.setup_sources([conference()])
        self.add_paper()
        self.catalogue()
        batch = self.lib.capture('conferences')
        before = self.ai.key(batch['papers'][0], self.ai.load())
        groups = batch['groups']
        groups[0]['folder'] = 'conferences/2026/OSDI'
        with self.lib.db() as db:
            db.execute("UPDATE batches SET groups_json=?, status='published' WHERE id=?", (json.dumps(groups), batch['id']))
        loaded = self.lib.load(batch['id'])
        self.assertEqual(loaded['groups'][0]['folder'], 'conferences/OSDI/2026')
        self.assertEqual(self.ai.key(loaded['papers'][0], self.ai.load()), before)
        reopened = self.make_radar([conference()]).paper_library
        with reopened.db() as db:
            stored = json.loads(db.execute('SELECT groups_json FROM batches WHERE id=?', (batch['id'],)).fetchone()[0])
        self.assertEqual(stored[0]['folder'], 'conferences/OSDI/2026')
        self.assertEqual(reopened.load(batch['id'])['status'], 'published')

    def test_ignored_journal_editorial_does_not_block_abstracts_and_confirmation_is_separate(self):
        src = {**journal(), 'paper_exclusions': [{'id': 'tpds:editorial', 'title': 'A systems paper editorial',
                'year': 2026, 'reason': 'User excluded an editorial without an abstract',
                'evidence': 'https://doi.org/10.1234/editorial'}]}
        self.setup_sources([src])
        self.add_paper('research')
        self.add_paper('editorial', summary='')
        with self.radar.reader() as reader:
            for id_ in ('research', 'editorial'):
                reader.set_tag((src['url'], id_), 'radar.paper', {'doi': '10.1234/' + id_, 'volume': '37', 'issue': '11',
                               'dates': [{'kind': 'published_print', 'value': '2026-11-01'}]})
        batch = self.lib.capture('papers')
        folder = self.lib.materials_root / batch['groups'][0]['folder']
        self.write_pdf(folder, 'A systems paper editorial',
                       'A systems paper editorial\nThis editorial has no abstract.\nhttps://doi.org/10.1234/editorial')
        updated = self.lib.import_manual(batch['id'])
        group = updated['groups'][0]
        self.assertEqual((group['count'], group['abstracts']), (1, 1))
        self.assertFalse(group['errors'])
        self.assertFalse(group['missing'])
        self.assertEqual(group['other_papers'][0]['id'], 'tpds:editorial')
        self.assertEqual(updated['status'], 'waiting')
        view = self.lib.view('papers')
        self.assertEqual(view['batch_status_label'], '摘要已齐')
        self.assertEqual(view['collection_totals']['unverified'], 1)
        report = json.loads((folder / 'pdf-extraction.json').read_text(encoding='utf-8'))
        self.assertTrue(report[0]['ignored'])
        self.assertTrue((folder / 'supplement.pdf').exists())
        self.assertNotIn('缺摘要：A systems paper editorial', self.lib.export(batch['id'], missing=True))
        with self.radar.reader() as reader:
            self.assertEqual(len(list(reader.get_entries())), 2)
        with patch('radar.personalization.requests.post') as model:
            confirmed = self.lib.confirm(batch['id'], src['id'], 1, 'User checked the official issue catalogue')
            model.assert_not_called()
        self.assertEqual(confirmed['status'], 'ready')
        self.assertEqual(confirmed['groups'][0]['expected'], 1)
        self.assertEqual(confirmed['groups'][0]['catalogue_expected'], 2)
        self.assertEqual(self.lib.import_manual(batch['id'])['status'], 'ready')
        fresh = self.lib.capture('papers', force=True)
        self.assertEqual(fresh['status'], 'ready')
        self.assertEqual(fresh['groups'][0]['expected'], 1)
        self.assertEqual(fresh['groups'][0]['catalogue_expected'], 2)
        html = fixtures.create_app(self.radar).test_client().get('/papers').get_data(as_text=True)
        self.assertIn('已忽略的其他文献 1 篇', html)
