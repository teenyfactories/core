"""Run against an isolated migrated PostgreSQL instance using an agent container."""
import os
import uuid
from concurrent.futures import ProcessPoolExecutor

import teenyfactories as tf
from teenyfactories import config, db
from teenyfactories.datastore import get_datastore
from teenyfactories.message_queue import base


def claim(args):
    jobs, bound = args
    return get_datastore().claim_next(jobs, bound)


if __name__ == '__main__':
    assert os.environ['POSTGRES_HOST'] == '127.0.0.1' and config.FACTORY_NAME == 'claim_fixture'
    key = uuid.uuid4().hex
    state = 'ready_' + key
    people = tf.collection('people')
    assert people._factory_name == 'shared'
    assert tf.collection('other')._factory_name is None
    tf.on_state('people', state).claim_id('slow').delay(hours=1).do(print)
    tf.on_state('people', state).claim_id('fast').priority(-2).do(print)
    for job in base._pending_registrations:
        base._handlers.setdefault(job['key'], {})[job['claim_id']] = job
    jobs = base._subscription_rows()
    assert jobs[0][0] == 'shared'
    with ProcessPoolExecutor(4) as pool:
        # Start independent worker processes before opening the parent connection.
        assert not any(pool.map(claim, [(jobs, 0)] * 4))
        people.set(key, state=state, data={'name': 'Ada'})
        assert claim((jobs, -2)) is None
        winners = [r for r in pool.map(claim, [(jobs, 0)] * 8) if r]
        assert len(winners) == 1 and winners[0]['_claim_id'] == 'fast'
    assert claim((jobs, 10)) is None
    people.set(key, data={'name': 'Grace'})
    assert claim((jobs, 10)) is None
    source, coll, status, tier, priority, _, slug = jobs[0]
    sibling = [(source, coll, status, tier, priority, 0, slug)]
    assert claim((sibling, 10))['_claim_id'] == 'slow'
    config.FACTORY_NAME = 'second_fixture'
    assert claim((jobs, 10))['data']['name'] == 'Grace'
    config.FACTORY_NAME = 'claim_fixture'
    people.set(key, state=state)
    assert claim((jobs, 10)) and not claim((jobs, 10))
    people.set(key, state='done')
    assert not claim((sibling, 10))
    people.remove(key)
    with db.transaction('shared') as cur:
        cur.execute("DELETE FROM factory_job_claims WHERE factory_name='shared' AND key=%s", (key,))
        assert cur.rowcount == 4
    print('Shared routing and independent PostgreSQL claims passed')
