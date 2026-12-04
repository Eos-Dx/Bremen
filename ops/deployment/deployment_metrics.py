#!/usr/bin/env python3
"""Emit safe Prometheus textfile metrics to stdout. No secret or patient fields."""
import json
from pathlib import Path


def main():
    base = Path('/var/lib/bremen-cd')
    state = json.loads((base / 'state.json').read_text())
    active = state['active']
    print('# TYPE bremen_cd_active_port gauge')
    print('bremen_cd_active_port', int(active['port']))
    print('# TYPE bremen_cd_transaction_open gauge')
    print('bremen_cd_transaction_open', int((base/'transaction.json').exists()))
    print('# TYPE bremen_cd_quarantined_images gauge')
    print('bremen_cd_quarantined_images', len(state.get('blocked', [])))
    print('# TYPE bremen_cd_last_success_timestamp_seconds gauge')
    print('bremen_cd_last_success_timestamp_seconds', int(state.get('last_success_epoch', 0)))
    print('# TYPE bremen_cd_last_rollback_timestamp_seconds gauge')
    print('bremen_cd_last_rollback_timestamp_seconds', int(state.get('last_rollback_epoch', 0)))

if __name__ == '__main__':
    main()
