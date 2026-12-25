import asyncio
import tempfile
import unittest
from pathlib import Path
from xgent_app.knowledge import KnowledgeDocuments, DocumentError, document_operation


class DocumentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        roots = {name: self.root / name for name in ('public', 'private')}
        for value in roots.values():
            value.mkdir()
        self.roots = roots
        ns = {
            'SKILL_PUBLIC_DIR': roots['public'],
            'SKILL_PRIVATE_DIR': roots['private'],
        }
        ns['list_skill_files'] = lambda: [
            prefix + f'{p.name}/SKILL.md'
            for k, prefix in [('public', ''), ('private', 'private/')]
            for p in roots[k].iterdir()
            if p.is_dir() and not p.name.startswith('.') and (p / 'SKILL.md').is_file()
        ]
        self.store = KnowledgeDocuments(ns)

    def tearDown(self):
        self.temp.cleanup()

    def test_new_standard_skills_are_unique_with_scripts_dir(self):
        a = self.store.create('skills')
        b = self.store.create('skills')
        self.assertTrue(a['path'].startswith('private/') and a['path'].endswith('/SKILL.md'))
        self.assertNotEqual(a['path'], b['path'])
        self.assertEqual(2, len(self.store.list('skills')))
        self.assertTrue((self.roots['private'] / a['slug'] / 'scripts').is_dir())
        with self.assertRaises(DocumentError):
            self.store.create('memories')

    def test_frontmatter_and_full_source_are_lossless_on_read(self):
        source = '---\nname: demo-skill\ndescription: 简介 **加粗**\nversion: 1.0.0\n---\n\n# 正文\n```python\nprint(1)\n```\n'
        a = self.store.create('skills', slug='demo-skill')
        saved = self.store.write('skills', a['path'], a['revision'], source)
        self.assertEqual(source, saved['content'])
        self.assertEqual('简介 **加粗**', saved['summary'])
        self.assertIn('print(1)', saved['body'])
        self.assertEqual('demo-skill', saved['name'])

    def test_editor_revisions_prevent_lost_updates(self):
        a = self.store.create('skills', slug='rev-test')
        b = self.store.write('skills', a['path'], a['revision'], '---\ndescription: new\n---\n')
        for operation in [
            lambda: self.store.write('skills', a['path'], a['revision'], 'old'),
            lambda: self.store.rename('skills', a['path'], a['revision'], 'oops'),
            lambda: self.store.stage_delete('skills', a['path'], a['revision']),
        ]:
            with self.assertRaises(DocumentError) as caught:
                operation()
            self.assertEqual(409, caught.exception.status)
        self.assertIn('new', self.store.read('skills', b['path'])['content'])

    def test_rename_moves_skill_directory_and_scripts_never_overwrites(self):
        a = self.store.create('skills', slug='orig-skill')
        (self.roots['private'] / 'orig-skill' / 'scripts' / 'run.sh').write_text('echo hi', encoding='utf8')
        a = self.store.write('skills', a['path'], a['revision'], '---\ndescription: 保留全文\n---\n正文')
        changed = self.store.rename('skills', a['path'], a['revision'], 'renamed-skill')
        self.assertEqual('private/renamed-skill/SKILL.md', changed['path'])
        self.assertTrue((self.roots['private'] / 'renamed-skill' / 'scripts' / 'run.sh').is_file())
        other = self.store.create('skills', slug='other-skill')
        with self.assertRaises(DocumentError):
            self.store.rename('skills', other['path'], other['revision'], 'renamed-skill')

    def test_delete_and_rollback_preserves_bundle_atomically(self):
        item = self.store.create('skills', slug='del-skill')
        ticket = self.store.stage_delete('skills', item['path'], item['revision'])
        self.assertEqual([], self.store.list('skills'))
        self.store.finish_delete(ticket, rollback=True)
        self.assertEqual(item['content'], self.store.read('skills', item['path'])['content'])
        ticket = self.store.stage_delete('skills', item['path'], item['revision'])
        self.store.finish_delete(ticket)
        self.assertFalse((self.roots['private'] / 'del-skill').exists())

    def test_traversal_legacy_paths_reserved_names_and_symlinks_rejected(self):
        item = self.store.create('skills', slug='safe-skill')
        for bad in ['../bad/SKILL.md', 'private/../../bad/SKILL.md', '/absolute/SKILL.md', 'private/flat.md', 'private/safe-skill/other.md']:
            with self.subTest(path=bad), self.assertRaises(DocumentError):
                self.store.read('skills', bad)
        for bad in ['../bad', 'a/b', 'CON', '.secret']:
            with self.subTest(name=bad), self.assertRaises(DocumentError):
                self.store.rename('skills', item['path'], item['revision'], bad)
        outside = self.root / 'outside.md'
        outside.write_text('do not touch', encoding='utf8')
        link_dir = self.roots['private'] / 'link-skill'
        link_dir.mkdir()
        try:
            (link_dir / 'SKILL.md').symlink_to(outside)
        except OSError:
            self.skipTest('symlink unavailable')
        with self.assertRaises(DocumentError):
            self.store.read('skills', 'private/link-skill/SKILL.md')
        self.assertEqual('do not touch', outside.read_text())

    def test_concurrent_writers_are_serialized_and_one_stale_edit_is_rejected(self):
        item = self.store.create('skills', slug='conc-skill')

        async def check():
            async def write(text):
                async with document_operation(self.root / 'state.db'):
                    async with document_operation(self.root / 'state.db'):
                        try:
                            return await asyncio.to_thread(self.store.write, 'skills', item['path'], item['revision'], text)
                        except DocumentError:
                            return None

            return await asyncio.gather(write('---\ndescription: one\n---\n'), write('---\ndescription: two\n---\n'))

        result = asyncio.run(check())
        self.assertEqual(1, sum(r is not None for r in result))
