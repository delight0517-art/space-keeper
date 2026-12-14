"""Free RAM safely for builds: unload idle Ollama models and gracefully quit
allowlisted idle apps. Never force-kills; protected apps are never touched."""
import re
import subprocess

# Graceful-quit candidates (user delegated closing unused apps for builds).
QUIT_ALLOWLIST = [
    'Google Chrome', 'Safari', 'Firefox', 'Arc', 'Cursor', 'Slack', 'Discord',
    'Spotify', 'Notion', 'Figma', 'Telegram', 'zoom.us', 'Preview',
]
# Never quit these (build tooling, this agent host, recovery tools).
PROTECTED = {
    'Xcode', 'Simulator', 'Antigravity', 'Terminal', 'iTerm2', 'Finder',
    'Delete Fix', 'Auto Pomodoro', 'Focus Fence', 'For AI', 'ChatGPT', 'Codex',
    'Google Drive', 'MOasis', 'System Settings',
}


def free_mb():
    out = subprocess.run(['vm_stat'], capture_output=True, text=True).stdout
    page = int(re.search(r'page size of (\d+)', out).group(1))
    def pages(label):
        m = re.search(label + r':\s+(\d+)\.', out)
        return int(m.group(1)) if m else 0
    avail = pages('Pages free') + pages('Pages inactive') + pages('Pages speculative')
    return round(avail * page / 1048576)


def _running_apps():
    script = 'tell application "System Events" to get name of every application process whose background only is false'
    out = subprocess.run(['osascript', '-e', script], capture_output=True, text=True).stdout
    return [n.strip() for n in out.split(',') if n.strip()]


def _rss_mb(name):
    out = subprocess.run(['ps', '-axo', 'rss,comm'], capture_output=True, text=True).stdout
    total = 0
    for line in out.splitlines()[1:]:
        rss, _, comm = line.strip().partition(' ')
        if f'/{name}.app/' in comm or comm.endswith('/' + name):
            total += int(rss)
    return round(total / 1024)


def plan():
    running = _running_apps()
    quit_list = [
        {'app': a, 'rssMB': _rss_mb(a)}
        for a in running if a in QUIT_ALLOWLIST and a not in PROTECTED
    ]
    ollama = subprocess.run(['pgrep', '-f', 'llama-server'], capture_output=True, text=True).stdout.split()
    return {
        'freeMB': free_mb(),
        'quitCandidates': quit_list,
        'ollamaModelLoaded': bool(ollama),
        'protected': sorted(PROTECTED),
    }


def relieve(apply=False):
    before = plan()
    if not apply:
        return {'dryRun': True, **before}
    actions = []
    if before['ollamaModelLoaded']:
        ls = subprocess.run(['/opt/homebrew/bin/ollama', 'ps'], capture_output=True, text=True).stdout
        for line in ls.splitlines()[1:]:
            model = line.split()[0] if line.split() else ''
            if model:
                r = subprocess.run(['/opt/homebrew/bin/ollama', 'stop', model], capture_output=True, text=True)
                actions.append({'unloaded': model, 'rc': r.returncode})
    for row in before['quitCandidates']:
        r = subprocess.run(['osascript', '-e', f'tell application "{row["app"]}" to quit'],
                           capture_output=True, text=True, timeout=20)
        actions.append({'quit': row['app'], 'rc': r.returncode})
    return {'dryRun': False, 'freeMBBefore': before['freeMB'], 'freeMBAfter': free_mb(), 'actions': actions}
