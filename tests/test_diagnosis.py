"""Administrator path diagnosis: every node times the rest of the path; neighbours give segments."""
import asyncio
import json
import re
import threading
import unittest
from unittest.mock import patch

from test_server import Fixture
import database
import diagnosis
import errors
import execution


class FakeHub:
    def __init__(self, db):
        self.db, self.sessions, self.diagnostics = db, {}, {}

    async def database(self, fn, *, readonly=False):
        return fn(self.db)


class DiagnosisTests(Fixture, unittest.IsolatedAsyncioTestCase):
    def build(self):
        self.e, self.r = self.node('entry'), self.node('relay')
        self.ready(self.e, mode='passive')
        self.ready(self.r)
        with self.db:
            self.db.execute('UPDATE nodes SET wake_enabled=1,wake_port=40001 WHERE id=?', (self.e,))
        self.ident = self.save(self.graph([self.e, self.r]))
        self.settle()
        self.config = self.db.execute('SELECT * FROM configurations WHERE topology_id=?', (self.ident,)).fetchone()
        self.hub = FakeHub(self.db)
        self.rules = [r['id'] for r in json.loads(self.config['applied'])['rules']]

    def agent(self, nid, rtts):
        values, sent = iter(rtts), []

        async def send(message):
            sent.append(message)
            # One probe at a time: the agent drops a third concurrent one.
            self.assertEqual(sum(n == nid for n, _ in self.hub.diagnostics), 1)
            value = next(values)
            if value == 'drop':
                return
            future = self.hub.diagnostics[nid, message['id']][1]
            future.set_result(dict(status='ok', rtt=value) if value is not None
                              else dict(status='timeout', error='TCP 建连超时'))
        self.hub.sessions[nid] = dict(id='s', paused=False, send=send)
        return sent

    def passive(self, samples='49,50.5,51', error=''):
        """The woken passive node answers from its own thread, as the sync handler does."""
        node, asked = database.get_node(self.db, self.e), []

        async def send_packet(host, port, data):
            token = data.split(b'|')[2].decode()

            def reply():
                fields = dict(source='wake', agent_kind='passive', wake_id=token)
                begin = diagnosis.passive_request(node, dict(fields, phase='begin'))
                asked.append(int(re.search(r'^rule=(\d+)$', begin, re.M)[1]))
                diagnosis.passive_request(node, dict(fields, phase='diagnose', samples=samples, error=error))
            threading.Thread(target=reply).start()
        return patch.object(diagnosis.wake, 'send_packet', send_packet), asked

    async def run_diagnosis(self):
        return await diagnosis.run(self.hub, self.ident, self.config['id'])

    async def test_passive_entry_and_active_relay_give_each_segment_and_the_total(self):
        self.build()
        sent = self.agent(self.r, [30, 32, 31])
        wake, asked = self.passive()
        with wake:
            result = await self.run_diagnosis()
        self.assertEqual(asked, [self.rules[0]])
        self.assertEqual([m['rule_id'] for m in sent], [self.rules[1]] * 3)
        self.assertEqual({m['protocol'] for m in sent}, {'tcp-connect-v1'})
        self.assertEqual([n['rtt'] for n in result['nodes']], [50.5, 31])
        self.assertEqual([n['mode'] for n in result['nodes']], ['passive', 'active'])
        self.assertEqual(result['segments'], [dict(rtt=19.5, error=''), dict(rtt=31, error='')])
        self.assertEqual(result['total'], dict(rtt=50.5, error=''))
        self.assertEqual(diagnosis._passive, {})
        self.assertEqual(self.hub.diagnostics, {})

    async def test_a_failed_node_fails_only_its_neighbouring_segments(self):
        self.build()
        self.agent(self.r, [None, None, None])
        wake, _ = self.passive()
        with wake:
            result = await self.run_diagnosis()
        self.assertEqual(result['nodes'][1]['error'], 'TCP 建连超时')
        self.assertEqual(result['segments'][0], dict(rtt=None, error='relay 测量失败：TCP 建连超时'))
        self.assertEqual(result['segments'][1], dict(rtt=None, error='relay 测量失败：TCP 建连超时'))
        # The entry's own measurement still covers the whole path.
        self.assertEqual(result['total'], dict(rtt=50.5, error=''))

    async def test_passive_nodes_that_cannot_be_woken_explain_why(self):
        self.build()
        cases = [
            ("UPDATE nodes SET agent='0.7.0-rc.1' WHERE id=?", '被动 Agent 需更新到 0.7.0-rc.4'),
            ('UPDATE nodes SET wake_enabled=0 WHERE id=?', '未开启远程唤醒'),
        ]
        for statement, message in cases:
            with self.subTest(message=message):
                self.build()
                with self.db:
                    self.db.execute(statement, (self.e,))
                self.agent(self.r, [30, 30, 30])
                result = await self.run_diagnosis()
                self.assertEqual(result['nodes'][0]['error'], message)
                self.assertEqual(result['segments'][0]['error'], 'entry 测量失败：' + message)
                self.assertEqual(result['segments'][1], dict(rtt=30, error=''))
                self.assertIsNone(result['total']['rtt'])

    async def test_explicit_egress_on_a_passive_node_is_not_measured(self):
        self.build()
        applied = json.loads(self.config['applied'])
        applied['plan']['routing'] = ['', '']
        applied['rules'][0]['route'] = 'v2,cloud.example,10.0.0.2,ens3,-'
        with self.db:
            self.db.execute('UPDATE configurations SET applied=? WHERE id=?', (json.dumps(applied), self.config['id']))
        planned = diagnosis.plan(self.db, self.ident, self.config['id'])
        self.assertEqual(planned['hops'][0]['error'], '指定出口的被动节点暂不支持诊断')
        self.assertIsNone(planned['hops'][0]['method'])

    async def test_a_dropped_probe_is_given_up_and_the_next_one_sent(self):
        self.build()
        sent = self.agent(self.r, ['drop', 30, 31])
        wake, _ = self.passive()
        with wake, patch.object(diagnosis, 'PROBE_TIMEOUT', 0.2):
            result = await self.run_diagnosis()
        self.assertEqual(len(sent), 3)
        self.assertEqual(result['nodes'][1]['rtt'], 30.5)
        self.assertEqual(self.hub.diagnostics, {})

    async def test_asking_again_joins_the_running_diagnosis(self):
        self.build()
        sent = self.agent(self.r, [30, 30, 30])
        wake, asked = self.passive()
        with wake:
            first = asyncio.ensure_future(self.run_diagnosis())
            await asyncio.sleep(0)
            first.cancel()  # The dialog was closed; the server keeps going.
            second = await self.run_diagnosis()
        self.assertEqual((len(sent), len(asked)), (3, 1))
        self.assertEqual(second['total'], dict(rtt=50.5, error=''))
        self.assertEqual(diagnosis._running, {})
        third = asyncio.ensure_future(self.run_diagnosis())
        self.agent(self.r, [30, 30, 30])
        with self.passive()[0]:
            await third
        self.assertEqual(diagnosis._running, {})

    async def test_silent_passive_node_times_out(self):
        self.build()
        self.agent(self.r, [30, 30, 30])

        async def lost(host, port, data):
            pass
        with patch.object(diagnosis.wake, 'send_packet', lost), patch.object(diagnosis, 'DEADLINE', 0.3):
            result = await self.run_diagnosis()
        self.assertEqual(result['nodes'][0]['error'], '唤醒未响应')
        self.assertEqual(diagnosis._passive, {})

    async def test_passive_answers_only_its_own_wake_token(self):
        self.build()
        node = database.get_node(self.db, self.e)
        other = database.get_node(self.db, self.r)
        fields = dict(source='wake', agent_kind='passive', wake_id='ab' * 16, phase='begin')
        self.assertIsNone(diagnosis.passive_request(node, fields))
        diagnosis._passive['ab' * 16] = dict(node_id=self.e, rule_id=7, seen=False)
        try:
            self.assertIsNone(diagnosis.passive_request(other, fields))
            self.assertIsNone(diagnosis.passive_request(node, dict(fields, source='manual')))
            self.assertEqual(diagnosis.passive_request(node, fields), 'proto=2\naction=diagnose\nrule=7\n')
        finally:
            diagnosis._passive.clear()

    async def test_configuration_must_be_in_effect(self):
        self.build()
        with self.db:
            self.db.execute("UPDATE configurations SET state='pending' WHERE id=?", (self.config['id'],))
        with self.assertRaises(errors.UserError) as caught:
            diagnosis.plan(self.db, self.ident, self.config['id'])
        self.assertEqual(caught.exception.status, 409)
        with self.assertRaises(errors.UserError) as caught:
            diagnosis.plan(self.db, self.ident, 999999)
        self.assertEqual(caught.exception.field, 'configuration')

    def test_small_jitter_is_clamped_and_larger_disagreement_is_not_estimated(self):
        def segments(*rtts):
            return diagnosis.summarize(dict(configuration=1, name='c', target=dict(name='t'), hops=[
                dict(node_id=i, name=f'n{i}', mode='active', samples=[rtt], error='')
                for i, rtt in enumerate(rtts)
            ]))
        # Co-located nodes: within 1 ms the segment reads 0 and the rest is capped at the total.
        close = segments(20.0, 20.4)
        self.assertEqual(close['segments'], [dict(rtt=0.0, error=''), dict(rtt=20.0, error='')])
        self.assertEqual(close['total'], dict(rtt=20.0, error=''))
        # On a long path the allowance grows to 5% of the total.
        self.assertEqual([s['rtt'] for s in segments(200.0, 208.0)['segments']], [0.0, 200.0])
        far = segments(20.0, 30.0)
        self.assertEqual([s['rtt'] for s in far['segments']], [None, None])
        self.assertIn('无法估算', far['segments'][0]['error'])
        self.assertEqual(far['total'], dict(rtt=20.0, error=''))
        # Without the entry's total, a later node bounds its own segments.
        lost = diagnosis.summarize(dict(configuration=1, name='c', target=dict(name='t'), hops=[
            dict(node_id=1, name='a', mode='passive', samples=[], error='唤醒未响应'),
            dict(node_id=2, name='b', mode='active', samples=[30.0], error=''),
            dict(node_id=3, name='c', mode='active', samples=[30.8], error=''),
        ]))
        self.assertEqual([s['rtt'] for s in lost['segments']], [None, 0.0, 30.8])

    def test_older_passive_agent_still_receives_configuration(self):
        nid = self.node()
        self.ready(nid, mode='passive')
        with self.db:
            self.db.execute("UPDATE nodes SET agent='0.7.0-rc.1' WHERE id=?", (nid,))
        execution.ready(self.db, nid, 0)
        with self.db:
            self.db.execute("UPDATE nodes SET agent='0.6.5' WHERE id=?", (nid,))
        with self.assertRaisesRegex(errors.UserError, '等待 Agent 升级'):
            execution.ready(self.db, nid, 0)


if __name__ == '__main__':
    unittest.main()
