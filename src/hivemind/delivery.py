"""Durable outbound email intent. Callers hold the nightly lock throughout."""
import hashlib
import json
import os
from datetime import datetime, timezone

from .errors import HivemindError
from .pathio import io_path
from .store import atomic_write


def key(day, destination):
    return day + '|' + hashlib.sha256(destination.strip().lower().encode()).hexdigest()


class Ledger:
    def __init__(self, home):
        self.path = io_path(home / 'log' / 'delivery.json')
        try:
            self.rows = json.loads(self.path.read_text(encoding='utf-8')) if self.path.exists() else {}
        except (ValueError, UnicodeError) as exc:
            raise HivemindError('Invalid delivery ledger; reconcile before sending') from exc
        if not isinstance(self.rows, dict) or any(
            not isinstance(row, dict)
            or not all(isinstance(row.get(field), str) and row[field] for field in
                       ('day', 'destination', 'message_id', 'updated'))
            or row.get('status') not in ('pending', 'sent', 'retry')
            or entry_key != key(row['day'], row['destination'])
            for entry_key, row in self.rows.items()
        ):
            raise HivemindError('Invalid delivery ledger; reconcile before sending')

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(self.path, json.dumps(self.rows, sort_keys=True, indent=2))
        if os.name != 'nt':
            fd = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)

    def begin(self, days, destinations, message_id):
        for day in days:
            for destination in destinations:
                row = self.rows.get(key(day, destination))
                if row and row['status'] != 'retry':
                    if row['status'] == 'sent':
                        raise HivemindError(f'Email already sent for {day}; reconcile before another send')
                    raise HivemindError(f'Email outcome for {day} is uncertain; reconcile before retry')
        stamp = datetime.now(timezone.utc).isoformat()
        for day in days:
            for destination in destinations:
                self.rows[key(day, destination)] = {'day': day, 'destination': destination,
                    'message_id': message_id, 'status': 'pending', 'updated': stamp}
        self.save()

    def sent(self, days, destinations):
        for day in days:
            for destination in destinations:
                self.rows[key(day, destination)]['status'] = 'sent'
        self.save()

    def resolve(self, day, destination, outcome):
        k = key(day, destination)
        if k not in self.rows:
            raise HivemindError('No matching delivery record')
        if outcome == 'sent':
            self.rows[k]['status'] = 'sent'
        elif outcome == 'retry':
            self.rows[k]['status'] = 'retry'
        else:
            raise HivemindError('Unknown reconciliation outcome')
        self.save()
