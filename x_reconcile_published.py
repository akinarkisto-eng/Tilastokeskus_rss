#!/usr/bin/env python3
"""One-time, fail-closed reconciliation of a verified published X item."""
import json
import os
import subprocess
import sys
from pathlib import Path
from cryptography.fernet import Fernet

STATE = Path('.github/x-publisher-production-state.enc')
EXPECTED = 'https://stat.fi/fi/julkaisu/cmf5hmjn53tqo07upczrt6w5z'
CONFIRM = 'VAHVISTAN JULKAISTU X'


def git(*args):
    return subprocess.run(['git', *args], check=True, text=True, capture_output=True)


def main():
    if os.environ.get('CONFIRM_RECONCILE') != CONFIRM:
        raise RuntimeError('Explicit reconciliation confirmation missing')
    key = os.environ.get('X_STATE_KEY', '')
    if not key:
        raise RuntimeError('Missing X_STATE_KEY')
    cipher = Fernet(key.encode('ascii'))

    # Fetch newest state and refuse to overwrite any concurrent changes.
    git('fetch', 'origin', 'main')
    git('reset', '--hard', 'origin/main')
    if not STATE.is_file():
        raise RuntimeError('Production state file is missing')
    state = json.loads(cipher.decrypt(STATE.read_bytes()))
    if not state.get('initialized') or not state.get('refresh_token'):
        raise RuntimeError('Invalid production state')
    pending = state.get('pending')
    if not isinstance(pending, dict) or pending.get('id') != EXPECTED or pending.get('status') != 'publishing':
        raise RuntimeError('Pending item does not match the verified publication; no changes made')

    queue = state.get('queue', [])
    if not isinstance(queue, list):
        raise RuntimeError('Invalid queue')
    seen = state.get('seen', [])
    if not isinstance(seen, list):
        raise RuntimeError('Invalid publication history')
    if EXPECTED not in seen:
        seen.append(EXPECTED)
    state['queue'] = [item for item in queue if item.get('id') != EXPECTED]
    state.pop('pending')

    # Only the encrypted state is committed; a failed push cannot alter remote history.
    STATE.write_bytes(cipher.encrypt(json.dumps(state, ensure_ascii=False).encode('utf-8')))
    git('add', '--', str(STATE))
    git('commit', '-m', 'Reconcile verified published X item')
    try:
        git('push', 'origin', 'HEAD:main')
    except subprocess.CalledProcessError:
        raise RuntimeError('Push failed due to concurrent update; do not retry blindly') from None
    print('RECONCILED: verified published X item marked seen and pending cleared.')
    print('Other queued items retained:', len(state['queue']))
    print('No X API calls or posts were made.')


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        print('ERROR:', error, file=sys.stderr)
        sys.exit(1)
