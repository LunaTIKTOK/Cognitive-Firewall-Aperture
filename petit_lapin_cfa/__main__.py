"""Run one offline synthetic checkpoint start and resume."""

import json
import secrets
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from . import (
    AdvisoryFacts, CheckpointRecovery, EffectDispatch, PolicySnapshot,
    PolicyStore, SyntheticReceiver, make_head,
)


def main() -> None:
    with TemporaryDirectory(prefix='petit-lapin-cfa-') as directory:
        root = Path(directory).resolve()
        pack = root / 'pack.json'
        rule = dict(
            id='pilot', level='HARD', applies_in_states=['READ_ONLY'],
            allowed_next_states=['TRANSACTION'], intent_classes=['DATA_ACCESS'],
            violation_type='SYNTHETIC', required_action='REVIEW',
            human_review_required=True, required_fields=[],
        )
        pack.write_text(json.dumps(dict(pack='pilot', version=1, rules=[rule])),
                        encoding='utf-8')
        snapshot = PolicySnapshot([pack])
        policy_key = secrets.token_bytes(32)
        sender = root / 'sender.db'
        store = PolicyStore(sender, namespace='pilot', key=policy_key)
        head = make_head(namespace='pilot', key=policy_key, snapshot=snapshot,
                         epoch=1, previous_digest='0' * 64)
        store.create(snapshot=snapshot, head=head)
        receiver = SyntheticReceiver(root / 'receiver.db', 'lab',
                                     secrets.token_hex(16), secrets.token_bytes(32))
        receiver.provision(sender_path=sender)
        owner = EffectDispatch(
            store=store, snapshot=snapshot, pin=head.pin, grant_id='grant-01',
            principal='owner', evidence_digest='a' * 64,
            facts=AdvisoryFacts(True, True, True, 'NORMAL'),
            text='Synthetic durable draft', expires=int(time.time()) + 3600,
            work_id='work-01', receiver=receiver,
        )
        owner.provision()
        owner.issue()
        checkpoint = root / 'checkpoint.db'
        started = CheckpointRecovery(owner, checkpoint).start(owner.text)
        resumed = CheckpointRecovery(owner, checkpoint).resume()
        if started != resumed or resumed != owner.delivery_status():
            raise RuntimeError('Checkpoint receipt mismatch')
        if resumed['state'] != 'ACKED' or resumed['work_id'] != owner.work_id:
            raise RuntimeError('Expected acknowledged synthetic work')
        receipt = resumed['receipt']
        with closing(sqlite3.connect(receiver.path.as_uri() + '?mode=ro', uri=True)) as db:
            rows = db.execute('SELECT work_id, effect, receipt FROM synthetic_effect').fetchall()
        if rows != [(owner.work_id, owner.text, receipt)]:
            raise RuntimeError('Expected exactly one matching receiver effect')
        body = json.loads(receipt)['body']
        if body['authorized'] is not False or body['outcome'] != 'synthetic_effect_recorded':
            raise RuntimeError('Unexpected synthetic receipt')
        print(json.dumps(dict(state=resumed['state'], authorized=body['authorized'],
                              receiver_effects=len(rows), receipt_match=started == resumed),
                         sort_keys=True))


if __name__ == '__main__':
    main()
