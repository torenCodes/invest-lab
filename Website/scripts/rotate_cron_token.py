"""
Swap the GitHub token inside every cron-job.org entry that starts an Invest Lab scan.

Run it in a normal terminal when the GitHub token is about to expire:

    python Website/scripts/rotate_cron_token.py

It asks for two keys, typed or pasted with nothing shown on screen:
  1. the cron-job.org API key  (cron-job.org Console -> Settings)
  2. the NEW GitHub token      (fine-grained, invest-lab only, Actions: Read and write)

Neither key is ever printed, saved to disk, or accepted on the command line.

What it does, in order:
  - checks the new token can start scans (asks for a branch that doesn't exist, so nothing runs)
  - lists the entries it would change and waits for a "yes"
  - changes one entry, reads it back, and only then does the rest
  - reads every entry back to confirm the token changed and nothing else did
If a check fails, it puts that entry back the way it was and stops. Running it again skips the
entries that already have the new token.
"""

import getpass
import json
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from urllib.parse import urlsplit

CRON_API = 'https://api.cron-job.org'
GITHUB_API = 'https://api.github.com'
REPO = 'torenCodes/invest-lab'
PROBE_WORKFLOW = 'newsstand-scan.yml'
PROBE_REF = 'no-such-branch-permission-probe'

PAUSE = 0.3          # cron-job.org allows 5 requests a second
DAILY_LIMIT = 100    # and 100 a day on a free account
TIMEOUT = 20

# These move on their own whenever an entry runs, so they don't count as "changed".
LIVE_FIELDS = {'lastStatus', 'lastDuration', 'lastExecution', 'nextExecution', 'sslCertExpiry'}


class Stop(Exception):
    """A problem worth explaining in plain words. Never put a key in the message."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would forward the Authorization header, so refuse them all."""

    def redirect_request(self, *args, **kwargs):
        return None


_opener = urllib.request.build_opener(_NoRedirect)
_cron_requests = 0


def call(method, url, key, payload=None, accept='application/json'):
    """Returns (status, parsed body or None, headers). HTTP errors are returned, not raised."""
    headers = {
        'Authorization': f'Bearer {key}',
        'Content-Type': 'application/json',
        'Accept': accept,
        'User-Agent': 'token-rotation-script',
    }
    data = None if payload is None else json.dumps(payload).encode('utf-8')
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with _opener.open(req, timeout=TIMEOUT) as r:
            status, raw, resp_headers = r.status, r.read(), r.headers
    except urllib.error.HTTPError as e:
        status, raw, resp_headers = e.code, e.read(), e.headers
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise Stop(f'Could not reach {urlsplit(url).hostname} ({type(e).__name__}). Check the connection and run again.')
    try:
        body = json.loads(raw) if raw else None
    except ValueError:
        body = None
    return status, body, resp_headers


def cron(method, path, key, payload=None):
    global _cron_requests
    time.sleep(PAUSE)
    _cron_requests += 1
    status, body, _ = call(method, CRON_API + path, key, payload)
    if status == 200:
        return body or {}
    raise Stop({
        401: 'cron-job.org did not accept that API key. Copy it again from the Console, under Settings.',
        403: 'cron-job.org refused this computer. The API key has an IP restriction that does not include it.',
        429: 'cron-job.org says the request limit is used up (100 a day). Run this again tomorrow; '
             'finished entries are skipped.',
    }.get(status, f'cron-job.org answered {status} to {method} {path}.'))


# ── keys ────────────────────────────────────────────────────────────────────

def clean_key(text):
    """Drop paste debris: control characters, bracketed-paste markers, quotes, a leading 'Bearer'."""
    text = re.sub(r'\x1b\[20[01]~', '', text)
    text = ''.join(c for c in text if c.isprintable()).strip().strip('"\'')
    return re.sub(r'^bearer\s+', '', text, flags=re.I).strip()


def ask_key(label, pattern, hint):
    for _ in range(3):
        key = clean_key(getpass.getpass(f'{label} (hidden): '))
        if re.fullmatch(pattern, key):
            print(f'  got it, {len(key)} characters')
            return key
        if not key:
            print('  Nothing came through. Try a right-click to paste, then press Enter.')
        else:
            print(f"  That doesn't look right ({len(key)} characters). {hint}")
    raise Stop('No usable key after three tries. Nothing was changed.')


def check_github_token(token):
    """422 = allowed to start scans, and the made-up branch stopped it from starting one."""
    url = f'{GITHUB_API}/repos/{REPO}/actions/workflows/{PROBE_WORKFLOW}/dispatches'
    status, _, headers = call('POST', url, token, {'ref': PROBE_REF}, 'application/vnd.github+json')
    if status == 401:
        raise Stop('GitHub did not accept that token. Copy it again, or create a new one.')
    if status in (403, 404):
        raise Stop('The token works but cannot start scans. In GitHub, give it access to the invest-lab '
                   'repository and set Actions to "Read and write".')
    if status != 422:
        raise Stop(f'Unexpected answer from GitHub ({status}) while checking the token.')
    return parse_expiry(headers.get('github-authentication-token-expiration'))


def parse_expiry(text):
    """GitHub sends '2027-12-22 05:00:00 UTC' or '... -0500'; no header means no expiration."""
    if not text:
        return None
    for fmt in ('%Y-%m-%d %H:%M:%S %Z', '%Y-%m-%d %H:%M:%S %z'):
        try:
            d = datetime.strptime(text.strip(), fmt)
            return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return None


# ── entries ─────────────────────────────────────────────────────────────────

def workflow_of(url):
    """The workflow file an entry starts, or None if the entry isn't one of ours."""
    parts = urlsplit(url or '')
    if parts.scheme != 'https' or parts.hostname != urlsplit(GITHUB_API).hostname:
        return None
    m = re.fullmatch(rf'/repos/{re.escape(REPO)}/actions/workflows/([^/]+)/dispatches/?', parts.path, re.I)
    return m.group(1) if m else None


def headers_of(job):
    return dict((job.get('extendedData') or {}).get('headers') or {})


def auth_name(headers):
    return next((k for k in headers if k.lower() == 'authorization'), None)


def current_token(job):
    headers = headers_of(job)
    name = auth_name(headers)
    parts = headers[name].split(None, 1) if name else []
    return parts[1].strip() if len(parts) == 2 else None


def with_token(job, token):
    """The entry's extendedData with only the token replaced. Other headers and the body stay put."""
    headers = headers_of(job)
    headers[auth_name(headers)] = f'Bearer {token}'
    return {'headers': headers, 'body': (job.get('extendedData') or {}).get('body') or ''}


def everything_else(job):
    """All settings except the token and the fields that change by themselves."""
    rest = {k: v for k, v in job.items() if k not in LIVE_FIELDS and k != 'extendedData'}
    headers = headers_of(job)
    headers.pop(auth_name(headers), None)
    rest['headers'] = headers
    rest['body'] = (job.get('extendedData') or {}).get('body') or ''
    return rest


def when(job):
    s = job.get('schedule') or {}
    hours, minutes = s.get('hours') or [], s.get('minutes') or []
    if not hours or not minutes or -1 in hours or -1 in minutes:
        return 'custom schedule'
    times = [f'{h}:{m:02d}' for h in sorted(hours) for m in sorted(minutes)]
    return ', '.join(times[:6]) + (' ...' if len(times) > 6 else '') + f" {s.get('timezone', '')}"


def details(job_id, key):
    return cron('GET', f'/jobs/{job_id}', key)['jobDetails']


def swap(job, token, key):
    """Change one entry and prove it. On any doubt, restore it and stop."""
    path, title = f"/jobs/{job['jobId']}", job.get('title') or job['jobId']
    try:
        cron('PATCH', path, key, {'job': {'extendedData': with_token(job, token)}})
        after = details(job['jobId'], key)
        if current_token(after) != token:
            raise Stop('the new token did not stick')
        if everything_else(after) != everything_else(job):
            raise Stop('another setting changed too')
    except (Stop, KeyboardInterrupt) as problem:
        reason = str(problem) or 'interrupted'
        try:
            cron('PATCH', path, key, {'job': {'extendedData': job['extendedData']}})
            state = 'It was put back the way it was.'
        except Stop:
            state = 'It could not be put back automatically, so check this entry by hand.'
        raise Stop(f'Stopped at "{title}": {reason} {state}')


def run(cron_key, token, confirm=input):
    print('\nChecking the new GitHub token...')
    expires = check_github_token(token)
    if expires:
        days = (expires - datetime.now(timezone.utc)).days
        print(f'  It can start scans. It expires {expires:%B %d, %Y} ({days} days from now).')
        if days < 30:
            print('  That is soon. Make sure this is the NEW token, not the one being replaced.')
    else:
        print('  It can start scans. GitHub reports no expiration date.')

    print('\nReading your cron-job.org entries...')
    listing = cron('GET', '/jobs', cron_key)
    if listing.get('someFailed'):
        raise Stop('cron-job.org returned an incomplete list. Nothing was changed; try again in a few minutes.')
    listed = listing.get('jobs') or []
    ours = [j for j in listed if workflow_of(j.get('url'))]
    if not ours:
        raise Stop('No entries for the Invest Lab scans were found in this account. Nothing was changed.')
    needed = 1 + 3 * len(ours)
    if needed > DAILY_LIMIT:
        raise Stop(f'{len(ours)} entries need about {needed} requests, over the daily limit of {DAILY_LIMIT}.')

    jobs = [details(j['jobId'], cron_key) for j in ours]
    todo, done, odd = [], [], []
    for job in jobs:
        have = current_token(job)
        (odd if have is None else done if have == token else todo).append(job)

    label = {id(j): text for group, text in ((todo, 'change'), (done, 'already new'), (odd, 'NO KEY FOUND'))
             for j in group}
    width = max(len(str(j.get('title') or '')) for j in jobs)
    print()
    for job in jobs:
        off = '' if job.get('enabled') else '  (switched off)'
        print(f"  {label[id(job)]:<13} {str(job.get('title') or ''):<{width}}  "
              f"{workflow_of(job['url']):<24} {when(job)}{off}")
    print(f'\n  {len(todo)} to change, {len(done)} already new, {len(odd)} without a key, '
          f'{len(listed) - len(ours)} unrelated entries left alone.')
    if len({current_token(j) for j in todo}) > 1:
        print('  Note: these entries currently hold more than one key.')

    if todo:
        if confirm(f'\nReplace the token in {len(todo)} entries? Type yes: ').strip().lower() != 'yes':
            print('Nothing was changed.')
            return 0
        print()
        for n, job in enumerate(todo, 1):
            swap(job, token, cron_key)
            print(f"  {n:>2}/{len(todo)} done and checked: {job.get('title')}")

    print(f'\n{len(todo) + len(done)} of {len(jobs)} entries now hold the new token '
          f'({_cron_requests} of {DAILY_LIMIT} daily requests used by this run).')
    if odd:
        print('Entries with no key were left alone. Add the Authorization header to them by hand.')
        return 1
    print('Keep the old token until the next scans have run, then delete it in GitHub.')
    return 0


def main():
    if len(sys.argv) > 1:
        print(__doc__)
        return 0 if sys.argv[1] in ('-h', '--help') else 2
    if not sys.stdin.isatty():
        print('Run this in a normal terminal window so the keys can be typed without showing.')
        return 2
    try:
        cron_key = ask_key('cron-job.org API key', r'[A-Za-z0-9+/=_-]{20,}',
                           'It is one long code from the cron-job.org Console, under Settings.')
        token = ask_key('NEW GitHub token', r'github_pat_[A-Za-z0-9_]{40,}',
                        'It should start with github_pat_ (a fine-grained token).')
        return run(cron_key, token)
    except Stop as e:
        print(f'\n{e}')
        return 1
    except KeyboardInterrupt:
        print('\nCancelled. Entries marked "done and checked" were changed; the rest were not.')
        return 1


if __name__ == '__main__':
    sys.exit(main())
