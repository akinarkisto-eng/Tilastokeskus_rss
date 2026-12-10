#!/usr/bin/env python3
"""Refresh and persist the production OAuth token without publishing."""
import json
import os
from cryptography.fernet import Fernet
import x_production_publisher as publisher


def main():
    key = os.environ.get('X_STATE_KEY')
    if not key:
        raise RuntimeError('Missing production encryption key')
    cipher = Fernet(key.encode('ascii'))
    if not publisher.STATE.exists():
        raise RuntimeError('Production baseline is missing')
    state = json.loads(cipher.decrypt(publisher.STATE.read_bytes()))
    if not state.get('initialized') or not state.get('refresh_token'):
        raise RuntimeError('Invalid production state')
    if state.get('pending'):
        raise RuntimeError('UNRESOLVED PUBLISHING; do not rotate tokens until reconciled')
    access = publisher.renew_token(state)
    publisher.save_state(cipher, state, 'Rotate production X OAuth token (no publication)')
    print('Production refresh token rotated and encrypted state pushed.')
    user = publisher.request('https://api.x.com/2/users/me',
                             headers={'Authorization': 'Bearer ' + access})
    account = user.get('data', {})
    if (str(account.get('username', '')).lower() != publisher.EXPECTED_USER or
            str(account.get('id', '')) != publisher.EXPECTED_ID):
        raise RuntimeError('OAuth user mismatch; no posts made')
    print('Verified production X account: @' + publisher.EXPECTED_USER)
    print('Verified user ID: ' + publisher.EXPECTED_ID)
    print('No X posts were made.')


if __name__ == '__main__':
    main()
