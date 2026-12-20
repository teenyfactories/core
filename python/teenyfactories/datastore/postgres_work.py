"""Claim one current state occurrence for one logical job before dispatch."""
import os

from .. import config
from .postgres_rows import row_to_dict


class PostgresWork:
    def claim_next(self, subs, bound):
        from . import get_datastore

        grouped = {}
        for source, *job in subs:
            grouped.setdefault(source, []).append(job)
        # RLS scopes each transaction to one source. Compare heads without
        # reserving work in losing namespaces, then claim only the winner.
        if len(grouped) > 1:
            heads = [get_datastore(source)._next_local(jobs, bound, peek=True)
                     for source, jobs in grouped.items()]
            winner = min((head for head in heads if head), default=None)
            if winner is None:
                return None
            source = winner[-1]
        else:
            source = next(iter(grouped))
        return get_datastore(source)._next_local(grouped[source], bound)

    def _next_local(self, jobs, bound, peek=False):
        agent = config.AGENT_SLUG
        if not agent or config.FACTORY_NAME == 'unknown':
            raise ValueError('State jobs require a stable factory and agent slug')
        values = ','.join(['(%s,%s,%s,%s,%s,%s)'] * len(jobs))
        params = [value for job in jobs for value in job]
        params.extend([config.FACTORY_NAME, agent, self.factory_name, bound])
        sql = f"""
            WITH jobs(collection,state,tier,priority,delay,claim_id) AS (VALUES {values}),
            candidate AS (
                SELECT d.factory_name,d.collection,d.key,d.user_id,d.value,d.state,
                       d.created_at,d.updated_at,d.state_changed_at,j.claim_id,
                       %s::text AS subscriber_factory,%s::text AS agent_slug,j.tier,j.priority
                  FROM public.factory_data d
                  JOIN jobs j USING (collection,state)
                 WHERE d.factory_name=%s
                   AND d.state_changed_at + j.delay * INTERVAL '1 second' <= NOW()
                   AND (j.tier=0 OR j.priority<%s)
                   AND NOT EXISTS (
                       SELECT FROM public.factory_job_claims c
                        WHERE (c.factory_name,c.collection,c.key,c.state,c.state_changed_at,
                               c.subscriber_factory,c.agent_slug,c.claim_id)
                            = (d.factory_name,d.collection,d.key,d.state,d.state_changed_at,
                               %s,%s,j.claim_id))
                 ORDER BY j.tier,j.priority,d.state_changed_at,d.key,j.claim_id LIMIT 1
        """
        params.extend([config.FACTORY_NAME, agent])
        if peek:
            sql += ") SELECT tier,priority,state_changed_at,key,factory_name FROM candidate"
        else:
            sql += """
                FOR UPDATE OF d SKIP LOCKED),
            receipt AS (
                INSERT INTO public.factory_job_claims
                    (factory_name,collection,key,state,state_changed_at,subscriber_factory,agent_slug,claim_id,claimed_by)
                SELECT factory_name,collection,key,state,state_changed_at,subscriber_factory,agent_slug,claim_id,%s
                  FROM candidate ON CONFLICT DO NOTHING RETURNING 1)
            SELECT candidate.* FROM candidate,receipt"""
            params.append(config.AGENT_ID or f'pid-{os.getpid()}')
        with self.transaction() as cur:
            cur.execute(sql, params)
            row = cur.fetchone()
        if peek or not row:
            return row
        return {**row_to_dict(row[:8]), 'state_changed_at': row[8], '_claim_id': row[9]}
