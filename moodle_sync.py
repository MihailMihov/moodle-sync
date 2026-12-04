#!/usr/bin/env python3
"""Mirror this semester's Moodle courses into a local folder (e.g. iCloud Drive).

  moodle_sync.py login              sign in; the token is stored in the Keychain
  moodle_sync.py sync [--dry-run]   download new and updated files
  moodle_sync.py sync --bootstrap   first run: adopt files that are already there
"""

import argparse
import base64
import collections
import datetime as dt
import fcntl
import hashlib
import html
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

STATE = Path(os.environ.get('MOODLE_SYNC_STATE', Path.home() / 'Library/Application Support/moodle-sync'))
CONFIG = Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config') / 'moodle-sync/config.toml'
UA = 'Mozilla/5.0 (moodle-sync)'
AUTH_ERRORS = ('invalidtoken', 'accessexception')
DAY = 86400


class AuthError(Exception):
    pass


class Offline(Exception):
    pass


class NotAFile(Exception):
    """The link is not something to download; remember that and don't try again."""


def log(msg):
    print(f'{dt.datetime.now():%Y-%m-%d %H:%M:%S} {msg}', flush=True)


def notify(msg):
    msg = msg.replace('\\', '\\\\').replace('"', '\\"')
    subprocess.run(['/usr/bin/osascript', '-e', f'display notification "{msg}" with title "Moodle sync"'],
                   capture_output=True)


def load_config():
    cfg = tomllib.loads(CONFIG.read_text())
    cfg['root'] = Path(cfg['root']).expanduser()
    cfg['site'] = cfg['site'].rstrip('/')
    cfg['cap'] = cfg.get('max_file_mb', 200) * 1024 * 1024
    return cfg


# --- Keychain -----------------------------------------------------------------

def keychain_account(site):
    """Keychain item for a site: service moodle-sync, account = the site's host."""
    host = urllib.parse.urlsplit(site).hostname or ''
    if not re.fullmatch(r'[0-9A-Za-z.-]+', host):
        raise ValueError(f'unexpected site URL: {site}')
    return ['-s', 'moodle-sync', '-a', host]


def keychain_get(site):
    r = subprocess.run(['/usr/bin/security', 'find-generic-password', *keychain_account(site), '-w'], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else None


def keychain_set(site, token):
    if not re.fullmatch(r'[0-9A-Za-z]+', token):
        raise ValueError('unexpected token format')
    # `security -i` reads the command from stdin, so the token never shows up in `ps`.
    subprocess.run(['/usr/bin/security', '-i'], capture_output=True, text=True, check=True,
                   input=f"add-generic-password -U {' '.join(keychain_account(site))} -w {token}\n")
    if keychain_get(site) != token:
        raise RuntimeError('failed to store token in Keychain')


# --- HTTP ---------------------------------------------------------------------

def fetch(url, data=None, tries=3):
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, headers={'User-Agent': UA})
    for i in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return r.read(), r.headers.get_content_type()
        except urllib.error.HTTPError as e:
            if e.code < 500 or i == tries - 1:
                raise
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            if i == tries - 1:
                raise Offline(str(getattr(e, 'reason', e))) from None
        time.sleep(5 * 3 ** i)


def download_pdf(url, cap):
    """Download an external link if it is a PDF (Google Drive file links included)."""
    drive = re.search(r'drive\.google\.com/(?:file/d/|open\?id=|uc\?(?:.*&)?id=)([\w-]+)', url)
    if drive:
        url = f'https://drive.usercontent.google.com/download?id={drive[1]}&export=download&confirm=t'
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={'User-Agent': UA}), timeout=120) as r:
            if r.read(5) != b'%PDF-':  # don't pull a whole web page or video to find out
                raise NotAFile('not a PDF')
            body = b'%PDF-' + r.read(cap)
    except urllib.error.HTTPError as e:
        raise NotAFile(f'HTTP {e.code}') from None
    except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
        raise ValueError(str(getattr(e, 'reason', e))) from None
    if len(body) > cap:
        raise NotAFile('too large')
    return body


class Moodle:
    def __init__(self, site, token):
        self.site, self.token = site, token

    def call(self, fn, **params):
        flat = {}
        for k, v in params.items():
            if isinstance(v, list):
                flat.update({f'{k}[{i}]': x for i, x in enumerate(v)})
            else:
                flat[k] = v
        body, _ = fetch(f'{self.site}/webservice/rest/server.php',
                        {'wstoken': self.token, 'wsfunction': fn, 'moodlewsrestformat': 'json', **flat})
        res = json.loads(body)
        if isinstance(res, dict) and 'exception' in res:
            if res.get('errorcode') in AUTH_ERRORS:
                raise AuthError(res.get('message', res['errorcode']))
            raise RuntimeError(f"{fn}: {res.get('errorcode')}: {res.get('message')}")
        return res

    def download(self, url, size=0, mimetype=''):
        if '/webservice/pluginfile.php/' not in url:
            url = url.replace('/pluginfile.php/', '/webservice/pluginfile.php/', 1)
        body, ctype = fetch(f"{url}{'&' if '?' in url else '?'}token={self.token}")
        # pluginfile.php reports errors as a 200 with a JSON body.
        if body[:1] == b'{' and b'"errorcode"' in body[:2000]:
            try:
                err = json.loads(body)
            except ValueError:
                err = {}
            if err.get('errorcode') in AUTH_ERRORS:
                raise AuthError(err.get('error', err['errorcode']))
            raise ValueError(f"Moodle error {err.get('errorcode', '?')}")
        if size and len(body) != size:
            raise ValueError(f'expected {size} bytes, got {len(body)}')
        if ctype == 'text/html' and 'html' not in mimetype:
            raise ValueError('got an HTML page instead of the file')
        return body


# --- Naming -------------------------------------------------------------------

def clean(s):
    s = html.unescape(re.sub(r'<[^>]*>', '', s))
    s = re.sub(r'[/\\:*?"<>|]', ' - ', s)
    s = unicodedata.normalize('NFC', re.sub(r'\s+', ' ', s)).strip().strip('.').strip()
    while len(s.encode()) > 180:
        s = s[:-1].rstrip()
    return s or 'untitled'


def date_range(start):
    end = start + dt.timedelta(days=6)
    if start.month == end.month:
        return f'{start:%d}-{end:%d %b}'
    return f'{start:%d %b}-{end:%d %b}'


def section_folder(course_dir, section, start):
    """General, Week NN - 07-13 Sep (Moodle's default week titles), Week NN - <title>, or the section title."""
    idx, name = section['section'], clean(section.get('name') or '')
    if idx == 0:
        return 'General'
    if re.fullmatch(r'\d{1,2} [A-Za-z]+ - \d{1,2} [A-Za-z]+', name):
        n, title = idx, date_range(start + dt.timedelta(weeks=idx - 1))
    elif m := re.match(r'week\s*0*(\d+)\b\W*(.*)', name, re.I):
        n, title = int(m[1]), m[2]
    else:
        return name
    if course_dir.is_dir():
        existing = sorted(d.name for d in course_dir.iterdir() if d.is_dir() and re.match(rf'Week 0*{n}\b', d.name))
        if existing:
            return existing[0]
    return f'Week {n:02d} - {title}' if title else f'Week {n:02d}'


# --- Sync engine --------------------------------------------------------------

@dataclass
class Item:
    key: str            # stable identity of the remote file
    dest: str           # path relative to root
    rev: str            # remote version; a change triggers a re-download
    get: Callable[[], bytes]
    course: str


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


class Syncer:
    def __init__(self, root, dry_run=False, bootstrap=False):
        self.root, self.dry_run, self.bootstrap = root, dry_run, bootstrap
        self.path = STATE / 'manifest.json'
        self.manifest = json.loads(self.path.read_text()) if self.path.exists() else {}
        self.files = self.manifest.setdefault('files', {})
        self.seen = self.manifest.setdefault('seen', {})  # sha -> path, from bootstrap hashing
        tracked = [m for m in self.files.values() if not m.get('skip')]
        self.by_sha = {**self.seen, **{m['sha']: m['path'] for m in tracked}}
        self.owned = {m['path'] for m in tracked}
        self.added, self.updated, self.failed = [], [], []
        self.today = dt.date.today().isoformat()

    def index_existing(self):
        log(f'Hashing existing files under {self.root} ...')
        for f in sorted(self.root.rglob('*')):
            if f.is_file() and f.name != '.DS_Store' and not f.name.startswith('.moodle-sync-'):
                self.seen.setdefault(sha256_file(f), str(f.relative_to(self.root)))
        self.by_sha = {**self.seen, **self.by_sha}

    def save(self):
        if self.dry_run:
            return
        tmp = self.path.with_suffix('.tmp')
        tmp.write_text(json.dumps(self.manifest, indent=1, sort_keys=True))
        os.replace(tmp, self.path)

    def record(self, it, path, sha, edited=False):
        f = self.root / path
        st = f.stat() if f.exists() else None
        self.files[it.key] = dict(path=path, rev=it.rev, sha=sha, size=st.st_size if st else 0,
                                  mtime=int(st.st_mtime) if st else 0, edited=edited)
        self.by_sha.setdefault(sha, path)
        self.owned.add(path)

    def unchanged(self, m):
        f = self.root / m['path']
        if m.get('edited') or not f.exists():
            return False
        st = f.stat()  # stat never makes iCloud download an evicted file
        return st.st_size == m['size'] and int(st.st_mtime) == m['mtime']

    def write(self, rel, data):
        if self.dry_run:
            return
        dest = self.root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix='.moodle-sync-', dir=dest.parent)
        try:
            with os.fdopen(fd, 'wb') as f:
                f.write(data)
            os.chmod(tmp, 0o644)
            os.replace(tmp, dest)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def unique(self, rel):
        p = Path(rel)
        for i in range(2, 1000):
            cand = str(p.with_name(f'{p.stem} ({i}){p.suffix}'))
            if not (self.root / cand).exists() and cand not in self.owned:
                return cand
        raise RuntimeError(f'no free name for {rel}')

    def run(self, it):
        m = self.files.get(it.key)
        if m and (m.get('skip') or m['rev'] == it.rev):
            return
        if m and not (self.root / m['path']).exists():
            m['rev'] = it.rev  # deleted or moved by the user: respect that
            return
        try:
            data = it.get()
        except NotAFile as e:
            self.files[it.key] = dict(skip=str(e), dest=it.dest)
            log(f'skipped  {it.dest}: {e}')
            return
        sha = hashlib.sha256(data).hexdigest()
        if m:
            if sha == m['sha']:
                m['rev'] = it.rev
                return
            if self.unchanged(m):
                backup = STATE / 'backups' / self.today / m['path']
                if not self.dry_run:
                    backup.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(self.root / m['path'], backup)
                rel = m['path']
            else:
                p = Path(m['path'])
                rel = str(p.with_name(f'{p.stem} (updated {self.today}){p.suffix}'))
                rel = self.unique(rel) if (self.root / rel).exists() else rel
            self.write(rel, data)
            log(f'updated  {rel}')
            self.record(it, rel, sha)
            self.updated.append((it.course, rel))
            return
        # New remote file. Already have the same content somewhere?
        if sha in self.by_sha and (self.root / self.by_sha[sha]).exists():
            self.record(it, self.by_sha[sha], sha)
            return
        rel = it.dest
        if (self.root / rel).exists() and rel not in self.owned:
            local_sha = sha256_file(self.root / rel)
            if local_sha == sha or self.bootstrap:
                # Same file, or (on bootstrap) an earlier synced copy you have annotated since.
                self.record(it, rel, sha, edited=local_sha != sha)
                return
        if (self.root / rel).exists() or rel in self.owned:
            rel = self.unique(rel)
        self.write(rel, data)
        log(f'added    {rel}')
        self.record(it, rel, sha)
        self.added.append((it.course, rel))


# --- Sources ------------------------------------------------------------------

def link_item(url, dest, course, cap, today):
    # External files have no version info, so recheck them once a day.
    return Item(key=f'url:{url}', dest=dest, rev=today, course=course, get=lambda: download_pdf(url, cap))


def course_items(mo, course, assignments, cfg, syncer):
    code = clean(course['shortname'])
    course_dir = cfg['root'] / code
    start = dt.date.fromtimestamp(course['startdate'])
    items, folders, html_parts = [], {}, [course.get('summary') or '']

    def add_file(cmid, folder, title, f, single):
        if Path(f['filename']).suffix.lower() in ('.html', '.htm'):
            return
        if single:
            ext = Path(f['filename']).suffix
            name = title if title.lower().endswith(ext.lower()) else title + ext
        else:
            name = '/'.join([title, *(clean(p) for p in (f.get('filepath') or '/').split('/') if p), clean(f['filename'])])
        size = f.get('filesize', 0)

        def get():
            if size > cfg['cap']:
                raise NotAFile('too large')
            return mo.download(f['fileurl'], size, f.get('mimetype', ''))
        items.append(Item(key=f"moodle:{course['id']}:{cmid}:{f.get('filepath', '/')}{f['filename']}",
                          dest=f'{code}/{folder}/{name}', rev=f"{f.get('timemodified', 0)}:{size}", course=code, get=get))

    for sec in mo.call('core_course_get_contents', courseid=course['id']):
        folder = section_folder(course_dir, sec, start)
        html_parts.append(sec.get('summary') or '')
        for mod in sec.get('modules', []):
            folders[mod['id']] = folder
            if not mod.get('uservisible', True):
                continue
            title = clean(mod.get('name', ''))
            contents = mod.get('contents') or []
            html_parts.append(mod.get('description') or '')
            if mod['modname'] in ('resource', 'folder'):
                files = [c for c in contents if c.get('type') == 'file' and not c.get('isexternalfile')]
                for f in files:
                    add_file(mod['id'], folder, title, f, mod['modname'] == 'resource' and len(files) == 1)
            elif mod['modname'] == 'url' and contents:
                url = contents[0].get('fileurl', '')
                html_parts.append(f'href="{url}"')
                if not url.startswith('https://github.com/'):
                    items.append(link_item(url, f'{code}/{folder}/{title}.pdf', code, cfg['cap'], syncer.today))

    for a in assignments:
        files = a.get('introattachments') or []
        for f in files:
            add_file(a['cmid'], folders.get(a['cmid'], 'General'), clean(a['name']), f, len(files) == 1)

    repos = dict.fromkeys(m[1] for m in re.finditer(r'https://github\.com/([\w.-]+/[\w-]+)', '\n'.join(html_parts)))
    for repo in repos:
        if any(s in f'github.com/{repo}' for s in cfg.get('skip', [])):
            continue
        try:
            items += repo_items(repo, code, syncer)
        except subprocess.CalledProcessError as e:
            log(f'{code}: could not mirror {repo}: {e.stderr.strip()}')
            syncer.failed.append(repo)
    return items


def git(*args, cwd=None):
    return subprocess.run(['git', *args], cwd=cwd, capture_output=True, text=True, check=True).stdout


def repo_items(repo, code, syncer):
    """Mirror a GitHub repo linked from a course into <course>/<repo name>/ (without .git and HTML)."""
    d = STATE / 'repos' / repo.replace('/', '__')
    if not (d / '.git').exists():
        d.parent.mkdir(parents=True, exist_ok=True)
        git('clone', '-q', '--depth', '1', f'https://github.com/{repo}.git', str(d))
    else:
        git('fetch', '-q', '--depth', '1', 'origin', 'HEAD', cwd=d)
        git('reset', '-q', '--hard', 'FETCH_HEAD', cwd=d)
    files = []
    for line in git('ls-tree', '-r', '-z', 'HEAD', cwd=d).split('\0'):
        if line:
            meta, path = line.split('\t', 1)
            mode, kind, blob = meta.split()
            name = path.rsplit('/', 1)[-1]
            if kind == 'blob' and mode != '120000' and name != '.DS_Store' and not name.lower().endswith(('.html', '.htm')):
                files.append((path, blob))
    # Reuse the folder an earlier copy of the repo lives in (e.g. "Project"), if there is one.
    dirs = syncer.manifest.setdefault('repo_dirs', {})
    if repo not in dirs:
        votes = collections.Counter()
        for path, _ in files:
            p = syncer.by_sha.get(sha256_file(d / path), '')
            if p.endswith('/' + path):
                votes[p[:-len(path) - 1]] += 1
        dirs[repo] = votes.most_common(1)[0][0] if votes else f"{code}/{repo.split('/')[1]}"
    return [Item(key=f'git:{repo}:{path}', dest=f'{dirs[repo]}/{path}', rev=blob, course=code,
                 get=lambda p=d / path: p.read_bytes()) for path, blob in files]


def hook_items(cmd, cfg, today):
    """Run a hook that prints JSON lines {"url": ..., "dest": ...} for files Moodle only links to indirectly."""
    out = subprocess.run(cmd, cwd=CONFIG.parent, capture_output=True, text=True, check=True, timeout=600).stdout
    return [link_item(d['url'], d['dest'], d['dest'].split('/')[0], cfg['cap'], today)
            for d in map(json.loads, out.splitlines())]


# --- Commands -----------------------------------------------------------------

def auth_failed(reason):
    log(f'auth failed: {reason}. Run: moodle-sync login')
    stamp = STATE / 'auth-notified'
    if not stamp.exists() or time.time() - stamp.stat().st_mtime > DAY:
        notify('Moodle token expired or missing. Run moodle-sync login to renew it.')
        stamp.touch()
    return 2


def current_courses(courses, skip, now):
    """Courses that started this semester (Moodle end dates are unreliable, so they're ignored)."""
    return [c for c in courses
            if now - 200 * DAY <= c.get('startdate', 0) <= now + 30 * DAY and c['shortname'] not in skip]


def cmd_sync(args):
    cfg = load_config()
    STATE.mkdir(parents=True, exist_ok=True)
    lock = open(STATE / 'lock', 'w')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log('another sync is running')
        return 0
    if not cfg['root'].is_dir():
        log(f"{cfg['root']} does not exist")
        return 1

    token = keychain_get(cfg['site'])
    if not token:
        return auth_failed('no token in Keychain')
    mo = Moodle(cfg['site'], token)
    try:
        info = mo.call('core_webservice_get_site_info')
        courses = current_courses(mo.call('core_enrol_get_users_courses', userid=info['userid']),
                                  cfg.get('skip', []), time.time())
        assignments = collections.defaultdict(list)
        if courses:
            for c in mo.call('mod_assign_get_assignments', courseids=[c['id'] for c in courses])['courses']:
                assignments[c['id']] = c['assignments']
    except Offline as e:
        log(f'offline ({e}); will retry next run')
        return 0
    except AuthError as e:
        return auth_failed(e)

    syncer = Syncer(cfg['root'], dry_run=args.dry_run, bootstrap=args.bootstrap)
    if args.bootstrap:
        syncer.index_existing()
    sources = [(c['shortname'], lambda c=c: course_items(mo, c, assignments[c['id']], cfg, syncer)) for c in courses]
    sources += [(cmd[0], lambda cmd=cmd: hook_items(cmd, cfg, syncer.today)) for cmd in cfg.get('hooks', [])]
    try:
        for name, collect in sources:
            try:
                items = collect()
            except (AuthError, Offline):
                raise
            except Exception as e:
                log(f'{name}: failed to list files: {e}')
                syncer.failed.append(name)
                continue
            for it in items:
                try:
                    syncer.run(it)
                except (AuthError, Offline):
                    raise
                except Exception as e:
                    log(f'failed   {it.dest}: {e}')
                    syncer.failed.append(it.dest)
    except AuthError as e:
        syncer.save()
        return auth_failed(e)
    except Offline as e:
        syncer.save()
        log(f'went offline ({e}); will retry next run')
        return 0
    syncer.save()

    log(f"{'[dry run] ' if args.dry_run else ''}{len(syncer.added)} new, {len(syncer.updated)} updated, "
        f'{len(syncer.failed)} failed ({", ".join(c["shortname"] for c in courses)})')
    changed = syncer.added + syncer.updated
    if changed and not args.dry_run and not args.bootstrap:
        per = collections.Counter(course for course, _ in changed)
        notify(f'{len(syncer.added)} new, {len(syncer.updated)} updated: '
               + ', '.join(f'{c} ({n})' for c, n in sorted(per.items())))
    return 1 if syncer.failed else 0


def parse_launch_url(url, site, passport):
    payload = urllib.parse.unquote(url.strip().split('token=', 1)[1]).rstrip('/')
    parts = base64.b64decode(payload + '=' * (-len(payload) % 4)).decode().split(':::')
    if len(parts) < 2 or parts[0] != hashlib.md5((site + passport).encode()).hexdigest():
        raise ValueError('token was not issued for this login request; run login again')
    return parts[1]


def cmd_login(args):
    cfg = load_config()
    STATE.mkdir(parents=True, exist_ok=True)
    pending, result = STATE / 'login-pending', STATE / 'login-result'

    if args.receive:
        # Called by MoodleSyncLogin.app (the moodlemobile:// handler) with the URL on stdin.
        try:
            token = parse_launch_url(sys.stdin.read(), cfg['site'], pending.read_text().strip())
            info = Moodle(cfg['site'], token).call('core_webservice_get_site_info')
            keychain_set(cfg['site'], token)
            (STATE / 'auth-notified').unlink(missing_ok=True)
            msg = f"Signed in as {info.get('fullname', '?')}"
        except Exception as e:
            msg = f'Login failed: {e}'
        pending.unlink(missing_ok=True)
        result.write_text(msg)
        notify(msg)
        return 0

    passport = str(secrets.randbelow(10 ** 12))
    pending.write_text(passport)
    result.unlink(missing_ok=True)
    subprocess.run(['open', f"{cfg['site']}/admin/tool/mobile/launch.php?service=moodle_mobile_app"
                            f'&passport={passport}&urlscheme=moodlemobile'], check=True)
    print('Sign in to Moodle in your browser. When it asks to open "MoodleSyncLogin", allow it.')
    for _ in range(300):
        if result.exists():
            msg = result.read_text()
            result.unlink()
            print(msg)
            return 0 if msg.startswith('Signed in') else 1
        time.sleep(1)
    print('Timed out. Is MoodleSyncLogin.app installed (services.moodle-sync.enable)?')
    return 1


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest='cmd', required=True)
    s = sub.add_parser('sync')
    s.add_argument('--dry-run', action='store_true', help='download and compare, but write nothing')
    s.add_argument('--bootstrap', action='store_true', help='hash existing files first and adopt them')
    s.set_defaults(func=cmd_sync)
    l = sub.add_parser('login')
    l.add_argument('--receive', action='store_true', help=argparse.SUPPRESS)
    l.set_defaults(func=cmd_login)
    args = ap.parse_args()
    return args.func(args)


if __name__ == '__main__':
    sys.exit(main())
