import unittest
from test_server import Fixture, strip_611_schema
import configurations
import database
import errors
import migrations
import node_tags
import settings


class NodeTagTests(Fixture, unittest.TestCase):
    def test_configuration_labels_follow_entry_tags_before_and_after_apply(self):
        a, b = self.node('入口'), self.node('中转')
        tag = self.call('api_tag_save', dict(name='香港'))['id']
        self.call('api_node_edit', dict(tag_ids=[tag]), a)
        ident = self.call('api_topology_save', dict(graph=self.graph([a, b]), name='跨区转发'))['id']
        row = configurations.configs(self.db)['configs'][0]
        self.assertEqual(row['topology_name'], '跨区转发')
        self.assertEqual(row['entry_tags'], node_tags.listing(self.db, a))
        self.assertEqual(row['target_address']['id'], 'main')
        self.assertIsNone(row['connection'])
        self.ready(a, b)
        self.settle()
        self.call('api_tag_save', dict(name='HK', color='#22a35a'), tag)
        row = configurations.configs(self.db)['configs'][0]
        self.assertEqual(row['state'], 'active')
        self.assertEqual(row['entry_tags'][0]['name'], 'HK')
        self.assertEqual(row['topology_id'], ident)

    def test_multi_tags_shared_rename_remove_and_no_agent_change(self):
        a, b = self.node(), self.node()
        one = self.call('api_tag_save', dict(name='香港', color='#3b82f6'))['id']
        two = self.call('api_tag_save', dict(name='中转', color='#22a35a'))['id']
        before = [tuple(r) for r in self.db.execute('SELECT id,desired_generation,sort,group_id,weight FROM nodes')]
        self.call('api_node_edit', dict(tag_ids=[one, two]), a)
        self.call('api_node_edit', dict(tag_ids=[one]), b)
        self.assertEqual([t['id'] for t in self.call('api_node_get', {}, a)['node']['tags']], [one, two])
        self.call('api_tag_save', dict(name='区域 A', color='#123456'), one)
        self.assertEqual(node_tags.listing(self.db, b)[0]['name'], '区域 A')
        self.call('api_tag_delete', {}, one)
        self.assertEqual(node_tags.listing(self.db, b), [])
        self.assertEqual([t['id'] for t in node_tags.listing(self.db, a)], [two])
        self.assertEqual([tuple(r) for r in self.db.execute('SELECT id,desired_generation,sort,group_id,weight FROM nodes')], before)

    def test_bad_tags_are_atomic_and_catalogue_follows_node_order(self):
        a, b, c = [self.node(n) for n in 'ABC']
        tag = self.call('api_tag_save', dict(name='label'))['id']
        self.call('api_node_edit', dict(tag_ids=[tag]), a)
        for ids in ([999], [True], ['1'], '1'):
            with self.subTest(ids=ids), self.assertRaises(errors.UserError):
                self.call('api_node_edit', dict(tag_ids=ids, weight=42), a)
        self.assertEqual(database.get_node(self.db, a)['weight'], 0)
        self.assertEqual(node_tags.listing(self.db, a)[0]['id'], tag)
        with self.assertRaises(errors.UserError):
            self.call('api_tag_save', dict(name='LABEL'))
        with self.assertRaises(errors.UserError):
            self.call('api_tag_save', dict(name='unsafe', color='red;display:none'))
        group = self.call('api_group_add', dict(kind='nodes', name='first'))['id']
        self.call('api_node_edit', dict(group_id=group), c)
        self.call('api_node_edit', dict(group_id=group), a)
        default = database.default_group(self.db, 'nodes')
        self.call('api_order', dict(groups=[group, default], ids=[c, a, b]), 'nodes')
        resources = configurations.resources(self.db)
        self.assertEqual([g['id'] for g in resources['node_groups']], [group, default])
        self.assertEqual([n['id'] for n in resources['nodes']], [c, a, b])
        self.assertEqual(resources['nodes'][1]['tags'][0]['id'], tag)


class TagOrderTests(Fixture, unittest.TestCase):
    def test_tags_follow_the_saved_order_and_new_tags_go_last(self):
        a = self.node()
        one, two, three = [self.call('api_tag_save', dict(name=n))['id'] for n in ('一', '二', '三')]
        for ids in ([three, one], [three, one, two, two], [three, one, 999], [three, one, True], None):
            with self.subTest(ids=ids), self.assertRaises(errors.UserError):
                self.call('api_tag_order', dict(ids=ids))
        self.call('api_tag_order', dict(ids=[three, one, two]))
        four = self.call('api_tag_save', dict(name='四'))['id']
        self.call('api_node_edit', dict(tag_ids=[four, two, one]), a)
        self.assertEqual([t['id'] for t in self.call('api_tags')['tags']], [three, one, two, four])
        self.assertEqual([t['id'] for t in self.call('api_node_get', {}, a)['node']['tags']], [one, two, four])
        self.assertEqual(set(self.call('api_tags')['tags'][0]), {'id', 'name', 'color'})

    def test_upgrade_keeps_the_creation_order(self):
        ids = [self.call('api_tag_save', dict(name=n))['id'] for n in ('b', 'a', 'c')]
        with self.db:
            strip_611_schema(self.db)
            self.db.execute("PRAGMA user_version=610")
        self.db.close()
        self.db = migrations.init_db()
        self.assertEqual(self.db.execute("PRAGMA user_version").fetchone()[0], settings.DATABASE_VERSION)
        self.assertEqual([t['id'] for t in node_tags.catalog(self.db)], ids)
        self.assertEqual(self.call('api_tag_save', dict(name='d'))['id'], node_tags.catalog(self.db)[-1]['id'])
