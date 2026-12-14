"""Pre-format backup: copy -> verify -> Korean report. Local only, no LLM, never deletes."""
import fcntl
import json
import os
import random
import re
import stat
import subprocess
import time
from datetime import datetime
from pathlib import Path

from backup_ledger import _sha

# Regenerable things. The same lists drive rsync and verification, so they cannot disagree.
HOME_SKIP = ('.Trash', '.cache', '.npm', '.pub-cache', '.cocoapods', '.rustup', 'flutter', 'node_modules', 'Library')
LIBRARY = ('Keychains', 'LaunchAgents', 'MobileDevice', 'Preferences', 'Application Support',
           'Developer/Xcode/UserData', 'Developer/Xcode/Archives', 'Provisioning Profiles', 'Mail',
           'Messages', 'Safari', 'Calendars', 'Reminders', 'Containers', 'Group Containers',
           'Mobile Documents', 'Fonts', 'Services', 'Shortcuts', 'Application Scripts',
           'org.swift.swiftpm', 'Scripts', 'Workflows', 'Keyboard Layouts', 'KeyBindings',
           'Input Methods', 'ColorPickers', 'Colors', 'Spelling', 'Cookies', 'Accounts', 'Audio',
           'Sounds', 'PreferencePanes', 'Screen Savers')
SKIP_NAMES = ('node_modules', '.venv', 'DerivedData', '.dart_tool', '.local_dd', 'Intermediates.noindex')
DEV_PATHS = Path(__file__).with_name('dev-backup-paths.txt')  # user-editable: what --dev copies
SKIP_PATHS = ('.gradle/caches', '.cargo/registry', '.android/avd', 'Library/Caches')
SF_DATALESS = 0x40000000  # cloud-only placeholder; reading it would download it
CLOUD_MARKS = ('/Library/CloudStorage/', '/Volumes/GoogleDrive')
LIST_CAP = 100  # ponytail: report lists the first N of each kind; totals are exact


class Abort(Exception):
    pass


def _skipped(rel, name):
    return (name in SKIP_NAMES or name.endswith('.sock')
            or any(rel == p or rel.endswith('/' + p) for p in SKIP_PATHS))


def _walk(base, rel, denied):
    """Yield (relative path, lstat) for every file/link/dir rsync would copy under base/rel."""
    first = os.path.join(base, rel)
    try:
        yield rel, os.lstat(first)
    except OSError as exc:
        denied.append((first, exc.strerror))
        return
    if os.path.islink(first) or not os.path.isdir(first):
        return
    stack = [rel]
    while stack:
        current = stack.pop()
        try:
            entries = list(os.scandir(os.path.join(base, current)))
        except OSError as exc:
            denied.append((os.path.join(base, current), exc.strerror))
            continue
        for entry in entries:
            child = f'{current}/{entry.name}'
            if _skipped(child, entry.name):
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            yield child, info
            if stat.S_ISDIR(info.st_mode):
                stack.append(child)


def _git(repo, *args):
    env = {**os.environ, 'GIT_OPTIONAL_LOCKS': '0'}
    done = subprocess.run(['git', '-c', 'safe.directory=*', '-c', 'core.fsmonitor=false', '-C', str(repo), *args],
                          capture_output=True, text=True, errors='replace', timeout=600, env=env)
    return done.returncode, done.stdout.strip()


def _git_state(repo):
    head = _git(repo, 'rev-parse', '-q', '--verify', 'HEAD')[1]
    # %(objecttype) forces git to open each tip object, so a missing object fails here.
    code, refs = _git(repo, 'for-each-ref', '--format=%(refname) %(objectname) %(objecttype)')
    stashes = _git(repo, 'log', '-g', '--format=%H', 'refs/stash', '--')[1]
    return {'ok': code == 0, 'head': head, 'refs': refs, 'stash': stashes}


def _dev_paths(listing=None):
    lines = Path(listing or DEV_PATHS).read_text(encoding='utf-8').splitlines()
    return [ln.strip().rstrip('/') for ln in lines if ln.strip() and not ln.lstrip().startswith('#')]


def backup_scope(action='show', path=None, home=None, listing=None):
    """Show or change what `--dev` backs up, and point out git projects it would miss."""
    home = Path(home or Path.home()).resolve()
    listing = Path(listing or DEV_PATHS)
    if action in ('add', 'remove'):
        full = Path(os.path.abspath(home / os.path.expanduser(path or '')))
        if home not in full.parents:
            raise ValueError('홈 폴더 안의 경로만 지정할 수 있습니다.')
        name = str(full.relative_to(home))
        lines = listing.read_text(encoding='utf-8').splitlines()
        if action == 'add':
            if not os.path.lexists(full):
                raise ValueError(f'없는 경로입니다: {name}')
            if name not in _dev_paths(listing):
                lines.append(name)
        else:
            lines = [ln for ln in lines if ln.strip().rstrip('/') != name]
        listing.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    elif action != 'show':
        raise ValueError(f'알 수 없는 동작: {action}')
    paths = _dev_paths(listing)
    uncovered = []
    # ponytail: looks only at home, Desktop, Documents, Downloads and their direct children
    for base in (home, home / 'Desktop', home / 'Documents', home / 'Downloads'):
        for repo in base.glob('*/.git'):
            name = str(repo.parent.relative_to(home))
            if not name.startswith('.') and not any(name == p or name.startswith(p + '/') for p in paths):
                uncovered.append(name)
    return {'paths': paths, 'missing': [p for p in paths if not os.path.lexists(home / p)],
            'uncoveredProjects': sorted(set(uncovered)),
            'run': 'spacekeeper format-backup <드라이브> --dev',
            'note': '선별 백업은 포맷 전 전체 백업이 아닙니다. 포맷 기능은 없으며, 포맷 전에는 --dev 없이 실행하세요.'}


def _sources(home, apps_dir, brew_var, include_icloud=False, only=None):
    """(label, rsync cwd, relative item, destination subfolder)"""
    if only is not None:  # selective backup: exactly the listed home paths
        for name in only:
            if os.path.lexists(home / name):
                yield name, home, name, 'home'
        return
    for name in sorted(os.listdir(home)):
        if name not in HOME_SKIP and not _skipped(name, name):
            yield name, home, name, 'home'
    for name in LIBRARY:
        if name == 'Mobile Documents' and not include_icloud:
            continue
        if os.path.lexists(home / 'Library' / name):
            yield 'Library/' + name, home, 'Library/' + name, 'home'
    if apps_dir.is_dir():
        yield str(apps_dir), apps_dir.parent, apps_dir.name, 'system'
    if brew_var.is_dir():  # local databases live here
        for name in sorted(os.listdir(brew_var)):
            if name not in ('cache', 'log', 'homebrew'):
                yield f'{brew_var}/{name}', brew_var, name, 'brew-var'


def _classify(line):
    if 'No space left' in line:
        return 'space'
    if 'Permission denied' in line or 'Operation not permitted' in line:
        return '권한 거부'
    if 'vanished' in line or 'No such file' in line:
        return '실행 중 사라짐'
    if 'empty link' in line:
        return '빈 심볼릭 링크'
    return '기타 복사 오류'


def _copy(cwd, item, target, excludes, log):
    # No -E: macOS openrsync aborts the whole item on a read-only file with xattrs (every git object).
    command = ['rsync', '-aR']
    for pattern in (*SKIP_NAMES, *SKIP_PATHS, '*.sock', *excludes):
        command += ['--exclude', pattern]
    command += ['--', item, str(target) + '/']
    # No whole-item retry: a second pass over appDev takes hours, and _catch_up re-copies what changed.
    done = subprocess.run(command, cwd=cwd, capture_output=True, text=True, errors='replace')
    log.write(done.stderr)
    log.flush()
    return done.returncode, [ln for ln in done.stderr.splitlines() if ln.strip()]


def _inventory(folder, apps_dir, log):
    """Reinstall lists. A missing tool is simply recorded in the log."""
    commands = {
        'npm-global.txt': ['npm', 'ls', '-g', '--depth=0'],
        'uv-tools.txt': ['uv', 'tool', 'list'],
        'crontab.txt': ['crontab', '-l'],
        'macos.txt': ['sw_vers'],
        'brew-bundle.log': ['brew', 'bundle', 'dump', '--force', f'--file={folder / "Brewfile"}'],
    }
    for name, command in commands.items():
        try:
            done = subprocess.run(command, capture_output=True, text=True, errors='replace', timeout=600)
            (folder / name).write_text(done.stdout + done.stderr, encoding='utf-8')
        except (OSError, subprocess.TimeoutExpired) as exc:
            log.write(f'inventory {name}: {exc}\n')
    if apps_dir.is_dir():
        (folder / 'Applications.txt').write_text('\n'.join(sorted(os.listdir(apps_dir))) + '\n', encoding='utf-8')
    extra = [str(p) for p in Path('/Library/LaunchDaemons').glob('io.github.spacekeeper.*.plist')]
    if Path('/opt/homebrew/etc').is_dir():
        extra.append('/opt/homebrew/etc')
    if extra:
        subprocess.run(['rsync', '-a', '--', *extra, str(folder) + '/'], capture_output=True)


def _stale(sources, root, alive):
    """{(cwd, sub): [relative paths]} whose copy is absent or older/different than the source."""
    stale = {}
    for label, cwd, item, sub in sources:
        if not alive():
            raise Abort(f'마무리 점검 중 드라이브 연결이 끊겼습니다: {label}')
        for rel, info in _walk(str(cwd), item, []):
            if stat.S_ISDIR(info.st_mode):
                continue
            try:
                copied = os.lstat(os.path.join(root, sub, rel))
            except OSError:
                if not (stat.S_ISREG(info.st_mode) or (stat.S_ISLNK(info.st_mode) and os.readlink(os.path.join(cwd, rel)))):
                    continue
            else:
                if not stat.S_ISREG(info.st_mode) or (copied.st_size == info.st_size
                                                      and int(copied.st_mtime) == int(info.st_mtime)):
                    continue
            stale.setdefault((str(cwd), sub), []).append(rel)
    return stale


def _catch_up(sources, root, log, say, alive):
    """Last pass: re-copy only what changed while the long first copy was running."""
    for (cwd, sub), paths in _stale(sources, root, alive).items():
        say(f'마무리 재복사: {cwd} 에서 바뀐 파일 {len(paths)}개')
        log.write(f'== catch-up {cwd} ({len(paths)})\n')
        done = subprocess.run(['rsync', '-a', '--from0', '--files-from=-', cwd + '/', f'{root}/{sub}/'],
                              input='\0'.join(paths), capture_output=True, text=True, errors='replace')
        log.write(done.stderr)  # anything still wrong is caught by the verification that follows
        log.flush()


def _verify(sources, root, started, samples, alive):
    result = {'files': 0, 'bytes': 0, 'missing': [], 'size': [], 'changed': [], 'denied': [],
              'cloud_links': [], 'empty_links': [], 'dataless': 0, 'repos': [], 'linked_git': [],
              'sampled': 0, 'checksum': [], 'counts': {'missing': 0, 'size': 0, 'changed': 0}}
    reservoir = []
    seen = 0

    def note(kind, path):
        result['counts'][kind] += 1
        if len(result[kind]) < LIST_CAP:
            result[kind].append(path)

    for label, cwd, item, sub in sources:
        if not alive():
            raise Abort(f'검증 중 드라이브 연결이 끊겼습니다: {label}')
        for rel, info in _walk(str(cwd), item, result['denied']):
            source = os.path.join(cwd, rel)
            copy = os.path.join(root, sub, rel)
            if rel.rsplit('/', 1)[-1] == '.git':
                (result['repos'] if stat.S_ISDIR(info.st_mode) else result['linked_git']).append(
                    (os.path.dirname(source), os.path.dirname(copy)))
            if stat.S_ISLNK(info.st_mode):
                target = os.readlink(source)
                if not target:
                    result['empty_links'].append(source)
                    continue
                if any(mark in os.path.join(os.path.dirname(source), target) + '/' for mark in CLOUD_MARKS):
                    result['cloud_links'].append(f'{source} -> {target}')
            elif not stat.S_ISREG(info.st_mode):
                continue
            result['files'] += 1
            result['bytes'] += info.st_size
            try:
                copied = os.lstat(copy)
            except OSError:
                note('changed' if info.st_mtime >= started else 'missing', source)
                continue
            if stat.S_ISREG(info.st_mode):
                if copied.st_size != info.st_size:
                    note('changed' if info.st_mtime >= started else 'size', source)
                elif getattr(info, 'st_flags', 0) & SF_DATALESS:
                    result['dataless'] += 1
                elif info.st_mtime < started:
                    seen += 1
                    if len(reservoir) < samples:
                        reservoir.append((source, copy))
                    elif (slot := random.randrange(seen)) < samples:
                        reservoir[slot] = (source, copy)
    for source, copy in reservoir:
        try:
            same = _sha(Path(source)) == _sha(Path(copy))
        except OSError as exc:
            result['denied'].append((source, exc.strerror))
            continue
        result['sampled'] += 1
        if not same:
            result['checksum'].append(source)
    return result


def _check_git(repos, alive):
    rows = []
    for source, copy in repos:
        if not alive():
            raise Abort(f'git 검증 중 드라이브 연결이 끊겼습니다: {source}')
        try:
            before, after = _git_state(source), _git_state(copy)
            dirty = len(_git(source, 'status', '--porcelain')[1].splitlines())
            unpushed = _git(source, 'rev-list', '--count', '--branches', '--tags', '--not', '--remotes')[1] or '0'
            match = before == after
        except (OSError, subprocess.TimeoutExpired):
            before, dirty, unpushed, match = {'ok': False, 'stash': ''}, '?', '?', False
        rows.append({'path': source, 'match': match, 'sourceOk': before['ok'], 'dirty': dirty,
                     'unpushed': unpushed, 'stash': len(before['stash'].split())})
    return rows


def _section(title, rows, total=None):
    if not rows:
        return []
    total = len(rows) if total is None else total
    lines = ['', f'## {title} ({total}건)'] + [f'- `{row}`' for row in rows[:LIST_CAP]]
    if total > min(len(rows), LIST_CAP):
        lines.append(f'- … 외 {total - min(len(rows), LIST_CAP)}건')
    return lines


def _report(data):
    v, gaps = data['verify'], data['gaps']
    verdict = '원본과 백업이 일치합니다.' if not gaps else '백업은 끝났지만 확인할 항목이 있습니다: ' + ', '.join(gaps)
    lines = [f"# 포맷 대비 백업 보고서 — {data['finishedAt']}", '', f'**결과: {verdict}**', '',
             *([f"- ⚠️ **선별 백업입니다. 포맷 전 전체 백업이 아닙니다.** 대상: {', '.join(data['only'])}"] if data.get('only') else []),
             f"- 백업 위치: `{data['root']}`",
             f"- 검증한 파일·링크: {v['files']:,}개, {v['bytes'] / 1024 ** 3:.2f} GiB (크기 전수 비교)",
             f"- 내용(SHA-256) 표본: {v['sampled']}개 중 불일치 {len(v['checksum'])}개",
             f"- git 저장소: {len(data['git'])}개 (HEAD·refs·stash 대조, 불일치 {sum(not r['match'] for r in data['git'])}개)"]
    if data['encrypted'] is False:
        lines.append('- ⚠️ 이 드라이브는 **암호화되어 있지 않습니다.** 키·토큰 파일이 평문으로 들어 있으니 분실에 주의하세요.')
    if v['dataless']:
        lines.append(f"- 클라우드에만 있는 파일 {v['dataless']}개는 내용 검증을 건너뛰었습니다 (클라우드 원본을 지우지 마세요).")
    if data['git']:
        lines += ['', '## git 저장소', '', '| 저장소 | 대조 | 미커밋 | 미푸시 커밋 | stash |', '|---|---|---|---|---|']
        for r in data['git']:
            mark = '일치' if r['match'] else ('**불일치**' if r['sourceOk'] else '**원본 git 오류**')
            lines.append(f"| {r['path']} | {mark} | {r['dirty']} | {r['unpushed']} | {r['stash']} |")
    lines += _section('백업에 없는 파일', v['missing'], v['counts']['missing'])
    lines += _section('크기가 다른 파일', v['size'], v['counts']['size'])
    lines += _section('내용이 다른 파일', v['checksum'])
    lines += _section('백업 중에 바뀐 파일 (앱을 종료하고 다시 실행하면 반영)', v['changed'], v['counts']['changed'])
    lines += _section('읽을 수 없었던 항목 (권한 거부 — 터미널에 "전체 디스크 접근 권한"을 주고 다시 실행)',
                      [f'{p} — {why}' for p, why in v['denied']])
    lines += _section('복사 중 오류', data['errors'])
    lines += _section('빈 심볼릭 링크 (담을 내용이 없어 제외)', v['empty_links'])
    lines += _section('클라우드를 가리키는 링크 — 내용은 백업에 **없습니다**', v['cloud_links'])
    lines += _section('git 폴더가 다른 곳에 있는 작업 폴더 (원본 저장소가 백업됐는지 확인)',
                      [source for source, _ in v['linked_git']])
    lines += ['', '## 일부러 백업하지 않은 것',
              f"- 다시 만들거나 받을 수 있는 것: {', '.join((*SKIP_NAMES, *SKIP_PATHS))}",
              f"- 홈 최상위 제외: {', '.join(n for n in HOME_SKIP if n != 'Library')}",
              f"- `~/Library` 중 목록에 없는 폴더: {', '.join(data['libraryLeft']) or '없음'}",
              *([] if data['icloud'] else ['- iCloud Drive (`~/Library/Mobile Documents`)']),
              '- 시뮬레이터, 시스템 앱, 다른 사용자 계정, 위에 없는 홈 밖의 폴더']
    return '\n'.join(lines) + '\n'


RESTORE = """# 복원 순서

백업은 일반 폴더입니다. 아래 `<백업>` 은 이 문서가 있는 폴더입니다. 덮어쓰기 전에 대상을 확인하세요.

1. macOS 설치 후 같은 사용자 이름으로 계정을 만듭니다. 터미널에 "전체 디스크 접근 권한"을 줍니다.
2. 키체인·SSH: `<백업>/home/Library/Keychains`, `<백업>/home/.ssh` 를 먼저 복원합니다. 그다음 `chmod 700 ~/.ssh; chmod 600 ~/.ssh/*`
3. 앱: `<백업>/system/Applications` 의 앱을 `/Applications` 로 복사합니다. 스토어 앱·드라이버·보안 프로그램은 다시 설치합니다. 확장 속성은 백업되지 않으므로, 서명 오류로 안 열리는 앱도 다시 설치합니다.
4. 도구: `brew bundle --file=<백업>/inventory/Brewfile`, `inventory/npm-global.txt`, `inventory/uv-tools.txt` 참고.
5. 홈 데이터: `rsync -a <백업>/home/<항목> ~/` (Desktop, Documents, appDev, 설정 폴더 등 하나씩).
6. Library: 해당 앱을 종료한 상태에서 `Application Support`, `Containers`, `Group Containers`, `Preferences` 를 필요한 것만 복원합니다.
7. 로컬 데이터베이스: `<백업>/brew-var` 를 `/opt/homebrew/var` 로 복원합니다.
8. `node_modules`, `.venv` 는 백업에 없습니다. 각 프로젝트에서 다시 설치합니다.
9. `LaunchAgents`, `inventory/crontab.txt`, `inventory/io.github.spacekeeper.*.plist` 는 앱이 정상인지 확인한 뒤 켭니다.
"""

CHECKLIST = """# 포맷 전 체크리스트 (직접 확인)

- [ ] 모든 앱을 종료하고 백업을 마지막으로 한 번 더 실행해 보고서를 확인했다
- [ ] Apple ID, Google, GitHub 비밀번호를 이 Mac 없이도 알 수 있다
- [ ] 2단계 인증: 복구 코드를 적어 두었고, 인증 앱·보안 키가 이 Mac 말고 다른 기기에도 있다
- [ ] 로그인 키체인 암호(=이 Mac 로그인 암호)를 기억한다
- [ ] 코드 서명 인증서와 개인 키를 키체인 접근에서 `.p12` 로 내보냈고 그 암호를 안다
- [ ] 공동인증서(NPKI)·은행 인증서를 확인했다
- [ ] 백업 드라이브를 암호화했거나, 평문 키가 들어 있다는 것을 알고 안전하게 보관한다
- [ ] 미푸시 커밋과 stash 가 있는 저장소를 보고서에서 확인했다
- [ ] iCloud·Google Drive 업로드가 끝났다
- [ ] 라이선스 키, 유료 앱 계정을 적어 두었다
- [ ] 백업에서 파일 몇 개를 실제로 열어 보았다
"""


def _encrypted(volume):
    if not volume:
        return None
    text = subprocess.run(['diskutil', 'info', str(volume)], capture_output=True, text=True).stdout
    answers = re.findall(r'(?:Encrypted|FileVault):\s+(Yes|No)', text)
    return 'Yes' in answers if answers else None


def run(destination, *, home=None, apps_dir='/Applications', brew_var='/opt/homebrew/var',
        samples=200, say=print, include_icloud=False, only=None):
    home = Path(home or Path.home()).resolve()
    dest = Path(os.path.abspath(destination))
    volume = Path(*dest.parts[:3]) if dest.parts[1:2] == ('Volumes',) and len(dest.parts) > 2 else None
    if volume and not os.path.ismount(volume):
        raise Abort(f'{volume} 가 연결되어 있지 않습니다.')
    if not dest.is_dir():
        raise Abort(f'대상 폴더가 없습니다: {dest}')
    real = dest.resolve()
    if real == home or home in real.parents or real in home.parents:
        raise Abort('대상은 홈 폴더 밖이어야 합니다.')
    previous = sorted(p for p in dest.glob('MacBackup-*') if (p / 'home').is_dir())
    root = previous[-1] if previous else dest / f'MacBackup-{datetime.now():%Y-%m-%d}'
    device = os.stat(dest).st_dev

    def alive():
        try:
            return (not volume or os.path.ismount(volume)) and os.stat(dest).st_dev == device
        except OSError:
            return False

    for sub in ('home', 'system', 'brew-var', 'logs', 'inventory'):
        (root / sub).mkdir(parents=True, exist_ok=True)
    with (root / '.format-backup.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Abort('이 백업 폴더에 다른 백업이 이미 실행 중입니다.') from None
        return _locked_run(root, home, Path(apps_dir), Path(brew_var), volume, samples, say, alive, include_icloud, only)


def _locked_run(root, home, apps_dir, brew_var, volume, samples, say, alive, include_icloud, only=None):
    state_file = root / 'format-backup-state.json'
    try:
        if json.loads(state_file.read_text())['status'] != 'complete':
            say('지난 실행이 끝나지 않았습니다. 이어서 진행합니다.')
    except (OSError, ValueError, KeyError):
        pass
    started = time.time()
    stamp = f'{datetime.now():%Y%m%d-%H%M%S}'

    def save(status, **extra):
        state_file.write_text(json.dumps({'status': status, 'startedAt': stamp, **extra}, ensure_ascii=False) + '\n')

    save('running')
    (root / '복원-순서.md').write_text(RESTORE, encoding='utf-8')
    if not (root / '포맷-전-체크리스트.md').exists():  # keep the user's ticks
        (root / '포맷-전-체크리스트.md').write_text(CHECKLIST, encoding='utf-8')
    sources = list(_sources(home, apps_dir, brew_var, include_icloud, only))
    errors = []
    with (root / 'logs' / f'format-backup-{stamp}.log').open('w', encoding='utf-8', errors='replace') as log:
        for index, (label, cwd, item, sub) in enumerate(sources, 1):
            if not alive():
                raise Abort(f'드라이브 연결이 끊겼습니다 ({label} 앞). 다시 연결하고 같은 명령을 실행하면 이어집니다.')
            say(f'[{index}/{len(sources)}] {label}')
            log.write(f'== {label}\n')
            excludes = []
            if os.path.islink(cwd / item):
                if not os.readlink(cwd / item):
                    continue
            else:  # an empty symlink makes rsync fail, so leave it out (the report lists it)
                excludes = ['/' + rel for rel, info in _walk(str(cwd), item, [])
                            if stat.S_ISLNK(info.st_mode) and not os.readlink(os.path.join(cwd, rel))]
            code, lines = _copy(cwd, item, root / sub, excludes, log)
            if not alive():
                raise Abort(f'드라이브 연결이 끊겼습니다 ({label} 복사 중). 다시 연결하고 같은 명령을 실행하면 이어집니다.')
            kinds = [(_classify(line), line) for line in lines]
            if any(kind == 'space' for kind, _ in kinds):
                raise Abort('대상 드라이브의 공간이 부족합니다.')
            if code:
                errors += [f'{label}: [{kind}] {line}' for kind, line in kinds[:20]] or [f'{label}: rsync 종료 코드 {code}']
        say('마무리 점검: 백업 중에 바뀐 파일 다시 맞추기')
        _catch_up(sources, root, log, say, alive)
        say('설치 목록 저장')
        _inventory(root / 'inventory', apps_dir, log)
    say('검증: 파일 전수 비교 + 체크섬 표본')
    verify = _verify(sources, str(root), started, samples, alive)
    say(f"검증: git 저장소 {len(verify['repos'])}개")
    git = _check_git(verify['repos'], alive)
    gaps = [text for text, found in (
        ('누락 파일', verify['counts']['missing']), ('크기 불일치', verify['counts']['size']),
        ('내용 불일치', verify['checksum']), ('git 불일치', any(not r['match'] for r in git)),
        ('권한 거부', verify['denied']), ('복사 오류', errors),
        ('백업 중 변경', verify['counts']['changed'])) if found]
    library = home / 'Library'
    taken = {name.split('/')[0] for name in LIBRARY}
    data = {'only': only, 'icloud': include_icloud, 'finishedAt': f'{datetime.now():%Y-%m-%d %H:%M}', 'root': str(root), 'verify': verify,
            'git': git, 'gaps': gaps, 'errors': errors, 'encrypted': _encrypted(volume),
            'libraryLeft': sorted(n for n in os.listdir(library) if n not in taken) if library.is_dir() else []}
    text = _report(data)
    report = root / f'보고서-{stamp}.md'
    report.write_text(text, encoding='utf-8')
    (root / '보고서-최신.md').write_text(text, encoding='utf-8')
    save('complete', report=report.name, gaps=gaps)  # the completion marker
    return {'status': 'gaps' if gaps else 'ok', 'gaps': gaps, 'root': str(root), 'report': str(report),
            'files': verify['files'], 'repositories': len(git)}


def _ask_icloud():
    try:  # no answer (Enter, or nobody at the keyboard) means no
        return input('아이클라우드 백업을 하겠습니까? [y/N] ').strip().lower() in ('y', 'yes', 'ㅛ', '네', '예')
    except EOFError:
        return False


def main(destination, samples=200, dev=False):
    awake = None
    try:
        only = _dev_paths() if dev else None
        include_icloud = False if dev else _ask_icloud()
        awake = subprocess.Popen(['caffeinate', '-i', '-w', str(os.getpid())])
        result = run(destination, samples=samples, include_icloud=include_icloud, only=only, say=lambda text: print(text, flush=True))
    except Abort as exc:
        print(f'중단: {exc}')
        return 2
    except KeyboardInterrupt:
        print('중단했습니다. 같은 명령을 다시 실행하면 이어집니다.')
        return 2
    except OSError as exc:
        print(f'중단: {exc} — 드라이브를 확인하고 다시 실행하면 이어집니다.')
        return 2
    finally:
        if awake:
            awake.terminate()
    print(f"완료: {', '.join(result['gaps']) or '검증 이상 없음'}\n보고서: {result['report']}")
    return 1 if result['gaps'] else 0
