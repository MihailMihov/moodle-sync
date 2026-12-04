import base64
import datetime as dt
import hashlib
import os
import tempfile
import time
import unittest
from pathlib import Path

os.environ['MOODLE_SYNC_STATE'] = tempfile.mkdtemp()
import moodle_sync as ms  # noqa: E402


def item(key, dest, rev, data, course='CS-1'):
    return ms.Item(key=key, dest=dest, rev=rev, get=lambda: data, course=course)


class SyncerTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        ms.STATE = Path(tempfile.mkdtemp())

    def syncer(self, **kw):
        return ms.Syncer(self.root, **kw)

    def run_items(self, *items, **kw):
        s = self.syncer(**kw)
        if kw.get('bootstrap'):
            s.index_existing()
        for it in items:
            s.run(it)
        s.save()
        return s

    def test_new_file_then_noop(self):
        s = self.run_items(item('a', 'CS-1/W1/A.pdf', '1', b'aaa'))
        self.assertEqual((self.root / 'CS-1/W1/A.pdf').read_bytes(), b'aaa')
        self.assertEqual(len(s.added), 1)
        s = self.run_items(item('a', 'CS-1/W1/A.pdf', '1', b'aaa'))
        self.assertEqual(s.added + s.updated, [])
        self.assertEqual([p.name for p in (self.root / 'CS-1/W1').iterdir()], ['A.pdf'])

    def test_duplicate_content_is_linked_not_copied(self):
        s = self.run_items(item('a', 'CS-1/W1/A.pdf', '1', b'same'), item('b', 'CS-1/W2/B.pdf', '1', b'same'))
        self.assertFalse((self.root / 'CS-1/W2/B.pdf').exists())
        self.assertEqual(s.files['b']['path'], 'CS-1/W1/A.pdf')

    def test_update_replaces_untouched_file_and_backs_up(self):
        self.run_items(item('a', 'CS-1/A.pdf', '1', b'v1'))
        s = self.run_items(item('a', 'CS-1/A.pdf', '2', b'v2'))
        self.assertEqual((self.root / 'CS-1/A.pdf').read_bytes(), b'v2')
        self.assertEqual(len(s.updated), 1)
        backups = list((ms.STATE / 'backups').rglob('A.pdf'))
        self.assertEqual(backups[0].read_bytes(), b'v1')

    def test_update_keeps_user_edits(self):
        self.run_items(item('a', 'CS-1/A.pdf', '1', b'v1'))
        f = self.root / 'CS-1/A.pdf'
        f.write_bytes(b'v1 + my annotations')
        os.utime(f, (1, 1))
        s = self.run_items(item('a', 'CS-1/A.pdf', '2', b'v2'))
        self.assertEqual(f.read_bytes(), b'v1 + my annotations')
        new = self.root / f'CS-1/A (updated {dt.date.today()}).pdf'
        self.assertEqual(new.read_bytes(), b'v2')
        self.assertEqual(s.files['a']['path'], str(new.relative_to(self.root)))

    def test_same_content_new_rev_is_noop(self):
        self.run_items(item('a', 'CS-1/A.pdf', '1', b'v1'))
        s = self.run_items(item('a', 'CS-1/A.pdf', '2', b'v1'))
        self.assertEqual(s.updated, [])
        self.assertEqual(s.files['a']['rev'], '2')

    def test_deleted_file_not_redownloaded(self):
        self.run_items(item('a', 'CS-1/A.pdf', '1', b'v1'))
        (self.root / 'CS-1/A.pdf').unlink()
        called = []
        it = ms.Item('a', 'CS-1/A.pdf', '2', lambda: called.append(1) or b'v2', 'CS-1')
        self.run_items(it)
        self.assertFalse((self.root / 'CS-1/A.pdf').exists())
        self.assertEqual(called, [])

    def test_name_clash_with_unrelated_user_file(self):
        (self.root / 'CS-1').mkdir()
        (self.root / 'CS-1/A.pdf').write_bytes(b'mine')
        self.run_items(item('a', 'CS-1/A.pdf', '1', b'theirs'))
        self.assertEqual((self.root / 'CS-1/A.pdf').read_bytes(), b'mine')
        self.assertEqual((self.root / 'CS-1/A (2).pdf').read_bytes(), b'theirs')

    def test_bootstrap_adopts_existing_files(self):
        (self.root / 'CS-1/W1').mkdir(parents=True)
        (self.root / 'CS-1/W1/Renamed.pdf').write_bytes(b'exact')
        (self.root / 'CS-1/W1/B.pdf').write_bytes(b'annotated')
        s = self.run_items(item('a', 'CS-1/W1/A.pdf', '1', b'exact'),
                           item('b', 'CS-1/W1/B.pdf', '1', b'original'), bootstrap=True)
        self.assertEqual(s.added, [])
        self.assertEqual(s.files['a']['path'], 'CS-1/W1/Renamed.pdf')
        self.assertTrue(s.files['b']['edited'])
        # A later upstream change must not overwrite the annotated copy.
        self.run_items(item('b', 'CS-1/W1/B.pdf', '2', b'original v2'))
        self.assertEqual((self.root / 'CS-1/W1/B.pdf').read_bytes(), b'annotated')

    def test_non_pdf_drive_link_skipped_once(self):
        calls = []

        def get():
            calls.append(1)
            raise ms.NotAFile('not a PDF')
        self.run_items(ms.Item('drive:x', 'CS-1/Rec.pdf', 'd1', get, 'CS-1'))
        s = self.run_items(ms.Item('drive:x', 'CS-1/Rec.pdf', 'd2', get, 'CS-1'))
        self.assertEqual(calls, [1])
        self.assertEqual(s.failed, [])
        self.assertFalse((self.root / 'CS-1/Rec.pdf').exists())

    def test_dry_run_writes_nothing(self):
        s = self.run_items(item('a', 'CS-1/A.pdf', '1', b'v1'), dry_run=True)
        self.assertEqual(len(s.added), 1)
        self.assertFalse((self.root / 'CS-1').exists())
        self.assertFalse((ms.STATE / 'manifest.json').exists())


class FakeMoodle:
    def __init__(self, sections):
        self.sections = sections

    def call(self, fn, **kw):
        assert fn == 'core_course_get_contents'
        return self.sections

    def download(self, url, size=0, mimetype=''):
        return url.encode()


def f(name, path='/', size=10):
    return dict(type='file', filename=name, filepath=path, filesize=size, timemodified=5,
                fileurl=f'https://m/pluginfile.php/{name}')


class CourseItemsTest(unittest.TestCase):
    def items(self, sections, assignments=()):
        root = Path(tempfile.mkdtemp())
        (root / 'CS-1/Week 03 - custom').mkdir(parents=True)
        cfg = {'root': root, 'cap': 1 << 20, 'skip': []}
        course = {'id': 7, 'shortname': 'CS-1', 'startdate': int(time.mktime((2026, 9, 7, 0, 0, 0, 0, 0, -1)))}
        syncer = ms.Syncer(root, dry_run=True)
        return {i.dest: i for i in ms.course_items(FakeMoodle(sections), course, assignments, cfg, syncer)}

    def test_folders_and_names(self):
        secs = [
            dict(section=0, name='General', modules=[
                dict(id=1, modname='resource', name='Syllabus: v2', contents=[f('s.pdf')])]),
            dict(section=3, name='21 September - 27 September', modules=[
                dict(id=2, modname='resource', name='Notes', contents=[f('n.pdf')])]),
            dict(section=8, name='26 October - 1 November', modules=[
                dict(id=3, modname='folder', name='Exercises', contents=[f('e1.pdf'), f('x.pdf', '/sol/')]),
                dict(id=4, modname='resource', name='Page', contents=[f('index.html')]),
                dict(id=5, modname='resource', name='Hidden', uservisible=False, contents=[f('h.pdf')]),
                dict(id=6, modname='url', name='Slides', contents=[dict(type='url', fileurl='https://x/s')]),
            ]),
            dict(section=9, name='Week 9: Consensus &amp; more', modules=[
                dict(id=7, modname='folder', name='Single', contents=[f('only.pdf')])]),
            dict(section=14, name='Past exams', modules=[
                dict(id=8, modname='resource', name='2024', contents=[f('e.pdf')])]),
        ]
        items = self.items(secs, assignments=[dict(cmid=3, name='HW 1', introattachments=[f('hw.pdf')])])
        self.assertEqual(set(items), {
            'CS-1/General/Syllabus - v2.pdf',
            'CS-1/Week 03 - custom/Notes.pdf',
            'CS-1/Week 08 - 26 Oct-01 Nov/Exercises/e1.pdf',
            'CS-1/Week 08 - 26 Oct-01 Nov/Exercises/sol/x.pdf',
            'CS-1/Week 08 - 26 Oct-01 Nov/Slides.pdf',
            'CS-1/Week 08 - 26 Oct-01 Nov/HW 1.pdf',
            'CS-1/Week 09 - Consensus & more/Single/only.pdf',
            'CS-1/Past exams/2024.pdf',
        })
        self.assertEqual(items['CS-1/Week 08 - 26 Oct-01 Nov/Slides.pdf'].key, 'url:https://x/s')

    def test_oversized_file_skipped_without_download(self):
        items = self.items([dict(section=1, name='Week 1', modules=[
            dict(id=1, modname='resource', name='Video', contents=[f('v.mp4', size=2 << 20)])])])
        with self.assertRaises(ms.NotAFile):
            items['CS-1/Week 01/Video.mp4'].get()

    def test_date_range(self):
        self.assertEqual(ms.date_range(dt.date(2026, 9, 7)), '07-13 Sep')
        self.assertEqual(ms.date_range(dt.date(2026, 9, 28)), '28 Sep-04 Oct')


class MiscTest(unittest.TestCase):
    def test_current_courses(self):
        now = 1_800_000_000
        courses = [dict(shortname='NOW', startdate=now - 100 * ms.DAY), dict(shortname='OLD', startdate=now - 300 * ms.DAY),
                   dict(shortname='SKIP', startdate=now), dict(shortname='NEXT', startdate=now + 10 * ms.DAY)]
        self.assertEqual([c['shortname'] for c in ms.current_courses(courses, ['SKIP'], now)], ['NOW', 'NEXT'])

    def test_parse_launch_url(self):
        site, passport = 'https://moodle.example', '123'
        siteid = hashlib.md5((site + passport).encode()).hexdigest()
        url = 'moodlemobile://token=' + base64.b64encode(f'{siteid}:::abc123:::priv'.encode()).decode()
        self.assertEqual(ms.parse_launch_url(url, site, passport), 'abc123')
        with self.assertRaises(ValueError):
            ms.parse_launch_url(url, site, '999')

    def test_download_rejects_error_bodies(self):
        mo = ms.Moodle('https://m', 't')
        orig = ms.fetch
        try:
            ms.fetch = lambda url, data=None: (b'{"error":"x","errorcode":"invalidtoken"}', 'application/json')
            with self.assertRaises(ms.AuthError):
                mo.download('https://m/pluginfile.php/1/a.pdf')
            ms.fetch = lambda url, data=None: (b'<html>login</html>', 'text/html')
            with self.assertRaises(ValueError):
                mo.download('https://m/pluginfile.php/1/a.pdf', mimetype='application/pdf')
            ms.fetch = lambda url, data=None: (b'%PDF-short', 'application/pdf')
            with self.assertRaises(ValueError):
                mo.download('https://m/pluginfile.php/1/a.pdf', size=100)
        finally:
            ms.fetch = orig


if __name__ == '__main__':
    unittest.main()
