import base64
import json
import unittest
from urllib.parse import quote
from test_server import Fixture
from test_imports import ss_uri, enc_uri, reality_uri
import configurations, database, errors, proxy_formats, subscriptions, target_config

UUID = '00000000-0000-4000-8000-000000000001'


def examples():
    vmess = dict(v='2',ps='VMess',add='vm.example.com',port='443',id=UUID,aid='0',
                 scy='auto',net='ws',type='none',host='ws.example.com',path='/socket',tls='tls',sni='tls.example.com')
    return [ss_uri(), 'vmess://'+base64.b64encode(json.dumps(vmess).encode()).decode(),
            enc_uri().split('&security=')[0]+'&security=none#ENC',
            'trojan://p%40ss%3Aword@trojan.example.com:443?sni=tls.example.com#Trojan',
            'hy2://auth%3Asecret@hy.example.com?obfs=salamander&obfs-password=obfs&insecure=0#HY2',
            f'tuic://{UUID}%3Ap%40ss@tuic.example.com:443?congestion_control=bbr&udp_relay_mode=native#TUIC',
            'anytls://p%3Ass@tls.example.com:443?sni=s.example.com#AnyTLS',
            'socks5://user:p%40ss@socks.example.com:1080#SOCKS5',
            'https://user:p%3Ass@proxy.example.com:443?sni=tls.example.com#HTTP']


class FormatTests(unittest.TestCase):
    def test_nine_families_round_trip_rename_and_convert(self):
        for uri in examples():
            with self.subTest(uri=uri.split('://')[0]):
                node = proxy_formats.parse(uri)
                renamed = proxy_formats.parse(proxy_formats.share(node,'名称 + # &'))
                self.assertEqual(renamed['name'],'名称 + # &')
                self.assertEqual((node['host'],node['port']),(renamed['host'],renamed['port']))
                proxy = proxy_formats.mihomo(renamed,renamed['name'])
                self.assertEqual(proxy['server'],node['host'])
                self.assertEqual(proxy['name'],'名称 + # &')
        self.assertEqual(len({proxy_formats.parse(u)['protocol'] for u in examples()}),9)

    def test_enc_preserves_keys_transports_and_original_tls_identity(self):
        uri = enc_uri().split('&security=')[0]+'&security=tls&type=ws&path=%2Fsock#ENC'
        parsed = target_config.import_uri(uri)
        target = dict(type=parsed['protocol'],host=parsed['host'],port=parsed['port'],params=json.dumps(parsed['params']))
        node = proxy_formats.parse(target_config.connection(target,'entry.example.com',10001,'test')['uri'])
        self.assertEqual(dict(node['params']['share_query'])['sni'],'enc.example.com')
        proxy = proxy_formats.mihomo(node,'test')
        self.assertEqual(proxy['servername'],'enc.example.com')
        self.assertEqual(proxy['encryption'],dict(parsed['params']['share_query'])['encryption'])
        self.assertEqual(proxy['ws-opts']['path'],'/sock')
        self.assertEqual(proxy['ws-opts']['headers']['Host'],'enc.example.com')
        # An additional target IP must retain the same TLS identity and Host header.
        alias = dict(target, host='192.0.2.88', port=8443)
        second = proxy_formats.parse(target_config.connection(alias,'entry.example.com',10002,'other')['uri'])
        self.assertEqual(dict(second['params']['share_query'])['sni'],'enc.example.com')

    def test_external_reality_ipv6_and_unknown_fields_are_preserved(self):
        node = proxy_formats.parse(reality_uri())
        with self.assertRaises(ValueError): target_config.import_uri(reality_uri())
        proxy = proxy_formats.mihomo(node,'test')
        self.assertEqual((proxy['network'], proxy['xhttp-opts'], proxy['client-fingerprint']),
                         ('xhttp', {'path': '/my+path', 'mode': 'auto'}, 'firefox'))
        self.assertEqual(proxy_formats.parse(proxy_formats.share(node,'renamed'))['params'],node['params'])
        ipv6 = proxy_formats.parse('socks5://[2001:db8::1]:1080#IPv6')
        self.assertEqual(proxy_formats.mihomo(ipv6,'test')['server'],'2001:db8::1')
        self.assertIn('[2001:db8::1]',proxy_formats.share(ipv6,'renamed'))

    def test_invalid_input_is_rejected_without_network_or_type_errors(self):
        for uri in ['file:///etc/passwd','https://example.com/subscription?token=x','ss://invalid',
                    'vmess://W10=', 'vmess://eyJpZCI6MSwiaWQiOjJ9',
                    f'vless://{UUID}@example.com:443?encryption=invalid',
                    f'vless://{UUID}@example.com:443?security=tls&security=none',
                    'http://example.com:0','http://example.com:65536',
                    'anytls://p@example.com:443?insecure=maybe',
                    'http://example.com#bad%00name', 'http://example.com\nhttp://evil.test',
                    'ss://'+'a'*8192]:
            with self.subTest(uri=uri[:50]), self.assertRaises(ValueError): proxy_formats.parse(uri)

    def test_security_options_cannot_be_silently_discarded(self):
        for uri in ['hy2://p@example.com?pinSHA256=bad', 'https://example.com?insecure=1&skip-cert-verify=0',
                    f'vless://{UUID}@example.com:443?security=tls&pcs=bad']:
            with self.subTest(uri=uri), self.assertRaises(ValueError):
                proxy_formats.mihomo(proxy_formats.parse(uri),'test')
        node = proxy_formats.parse('hy2://p@example.com?pinSHA256='+'ab'*32)
        self.assertEqual(proxy_formats.mihomo(node,'test')['fingerprint'],'ab'*32)

    def test_links_convert_like_mihomo_imports_them(self):
        """Settings Mihomo has no use for are ignored, as Mihomo's own link import does."""
        convert = lambda uri: proxy_formats.mihomo(proxy_formats.parse(uri), 'test')
        key = base64.urlsafe_b64encode(b'p' * 32).decode().rstrip('=')
        vmess = 'vmess://' + base64.b64encode(json.dumps(dict(
            v='2', add='vm.example.com', port='443', id=UUID, net='ws', type='http', path='/', tls='tls',
            allowInsecure='1', verify_cert=True)).encode()).decode()
        for uri in (f'vless://{UUID}@r.example.com:443?security=reality&sni=s.example.com&pbk={key}&sid=ab&pqv=AAAA&ech=x',
                    f'vless://{UUID}@n.example.com:80?type=ws&security=none&sni=n.example.com&fp=chrome&allowInsecure=0&pbk=x',
                    f'vless://{UUID}@t.example.com:80?type=tcp&host=t.example.com&path=%2F&mode=multi',
                    f'vless://{UUID}@g.example.com:443?security=tls&type=grpc&serviceName=g&authority=g.example.com',
                    'trojan://p@t.example.com:443?type=ws&encryption=none&packetEncoding=xudp&vcn=t.example.com',
                    'hy2://p@h.example.com?fp=chrome&obfs=none&obfs-password=x', vmess,
                    f'tuic://{UUID}:p@u.example.com:443?version=5', ss_uri().split('#')[0] + '?group=g'):
            with self.subTest(uri=uri[:40]):
                convert(uri)
        self.assertEqual(convert(vmess)['skip-cert-verify'], True)
        self.assertEqual(convert(f'vless://{UUID}@v.example.com:443?security=reality&sni=s.example.com&pbk={key}'
                                 '&sid=ab&flow=xtls-rprx-vision-udp443')['flow'], 'xtls-rprx-vision')
        self.assertTrue(convert(ss_uri().split('#')[0] + '?uot=1')['udp-over-tcp'])
        ws = f'vless://{UUID}@w.example.com:443?security=tls&path=%2Fw&ed=2048'
        self.assertEqual(convert(ws + '&type=ws')['ws-opts'],
                         {'path': '/w', 'max-early-data': 2048, 'early-data-header-name': 'Sec-WebSocket-Protocol'})
        self.assertTrue(convert(ws + '&type=httpupgrade')['ws-opts']['v2ray-http-upgrade-fast-open'])
        # Do not silently drop certificate pins on conversion.
        pcs = f'vless://{UUID}@c.example.com:443?security=tls&pcs=' + 'AB:' * 31 + 'AB'
        self.assertEqual(convert(pcs)['fingerprint'], 'AB' * 32)
        self.assertNotIn('skip-cert-verify', convert(pcs + '&allowInsecure=1'))
        for suffix in ('', '&allowInsecure=1'):
            with self.assertRaisesRegex(ValueError, '指纹'):
                convert(pcs + ',' + 'cd' * 32 + suffix)

    def test_links_clash_imports_convert_and_transports_follow_the_xray_standard(self):
        key = base64.urlsafe_b64encode(b'p' * 32).decode().rstrip('=')
        convert = lambda uri: proxy_formats.mihomo(proxy_formats.parse(uri), 'test')
        vmess = lambda **kw: 'vmess://' + base64.b64encode(json.dumps(dict(
            dict(v='2', ps='VMess', add='vm.example.com', port='443', id=UUID, aid='0', tls='tls'), **kw)).encode()).decode()
        # Default values, empty values and spiderX set nothing in Mihomo.
        ss = convert(ss_uri().split('#')[0] + '?type=tcp&headerType=none&security=none&future=#SS')
        self.assertEqual(convert(f'vless://{UUID}@w.example.com:443?security=tls&type=ws&path=%2Fw&extra=%7B%7D')['ws-opts'],
                         {'path': '/w'})
        self.assertNotIn('plugin', ss)
        reality = convert(f'vless://{UUID}@r.example.com:443?encryption=none&security=reality&sni=s.example.com'
                          f'&fp=chrome&pbk={key}&sid=aabb&spx=%2F&type=tcp&headerType=none&flow=xtls-rprx-vision#R')
        self.assertEqual(reality['reality-opts'], {'public-key': key, 'short-id': 'aabb'})
        self.assertNotIn('network', reality)
        for uri in (f'vless://{UUID}@g.example.com:443?security=tls&type=grpc&authority=&serviceName=svc&mode=multi#G',
                    vmess(net='grpc', type='gun', path='svc')):
            with self.subTest(uri=uri[:30]):
                self.assertEqual(convert(uri)['grpc-opts'], {'grpc-service-name': 'svc'})
        # type=http is HTTP/2; headerType=http is HTTP/1.1 camouflage over TCP.
        for uri in (f'vless://{UUID}@h.example.com:443?security=tls&type=http&host=a.example.com%2Cb.example.com&path=%2Fh2#H',
                    vmess(net='h2', host='a.example.com,b.example.com', path='/h2')):
            with self.subTest(uri=uri[:30]):
                self.assertEqual({k: v for k, v in convert(uri).items() if k in ('network', 'h2-opts')},
                                 {'network': 'h2', 'h2-opts': {'path': '/h2', 'host': ['a.example.com', 'b.example.com']}})
        for uri in (f'vless://{UUID}@h.example.com:80?type=tcp&headerType=http&host=a.example.com&path=%2Fp#T',
                    vmess(net='tcp', type='http', host='a.example.com', path='/p', tls='')):
            with self.subTest(uri=uri[:30]):
                self.assertEqual({k: v for k, v in convert(uri).items() if k in ('network', 'http-opts')},
                                 {'network': 'http', 'http-opts': {'path': ['/p'], 'headers': {'Host': ['a.example.com']}}})
        # What Mihomo would turn into a different, broken proxy still stops the conversion.
        for uri in (ss_uri().split('#')[0] + '?type=ws&path=%2Fws',
                    f'vless://{UUID}@h.example.com:80?type=http#cleartext-h2',
                    'trojan://p@t.example.com:443?type=http#trojan-h2',
                    f'vless://{UUID}@x.example.com:443?security=tls&type=xhttp&mode=stream-two',
                    f'vless://{UUID}@x.example.com:443?security=tls&type=xhttp&extra=%5B%5D',
                    'trojan://p@t.example.com:443?type=xhttp#trojan-xhttp', vmess(net='xhttp'),
                    f'vless://{UUID}@g.example.com:443?security=tls&type=grpc&serviceName=svc&mode=stream-up',
                    vmess(net='kcp', type='wechat-video')):
            with self.subTest(uri=uri[:40]), self.assertRaises(ValueError):
                convert(uri)

    def test_xhttp_extra_converts_as_mihomo_reads_it(self):
        extra = dict(headers={'X-A': '1'}, noGRPCHeader=True, xPaddingBytes='100-1000', scMaxEachPostBytes=500000,
                     scMinPostsIntervalMs='10-50', sessionPlacement='query', sessionIDPlacement='header',
                     scMaxBufferedPosts=30, xmux=dict(maxConcurrency='16-32', hKeepAlivePeriod=30, unknown=1),
                     downloadSettings=dict(address='down.example.com', port=8443, security='reality',
                                           realitySettings=dict(publicKey='pk', shortId='ab'),
                                           tlsSettings=dict(serverName='d.example.com', fingerprint='chrome', alpn=['h2']),
                                           xhttpSettings=dict(path='/down', extra=dict(xmux=dict(maxConnections=4)))))
        proxy = proxy_formats.mihomo(proxy_formats.parse(
            f'vless://{UUID}@x.example.com:443?security=tls&sni=x.example.com&type=xhttp&host=cdn.example.com&path=%2Fx'
            f'&mode=packet-up&extra={quote(json.dumps(extra))}#X'), 'test')
        self.assertEqual(proxy['xhttp-opts'], {
            'path': '/x', 'host': 'cdn.example.com', 'mode': 'packet-up', 'headers': {'X-A': '1'}, 'no-grpc-header': True,
            'x-padding-bytes': '100-1000', 'sc-max-each-post-bytes': '500000', 'sc-min-posts-interval-ms': '10-50',
            'session-placement': 'header', 'reuse-settings': {'max-concurrency': '16-32', 'h-keep-alive-period': 30},
            'download-settings': {'server': 'down.example.com', 'port': 8443, 'tls': True, 'servername': 'd.example.com',
                                  'client-fingerprint': 'chrome', 'alpn': ['h2'],
                                  'reality-opts': {'public-key': 'pk', 'short-id': 'ab'}, 'path': '/down',
                                  'reuse-settings': {'max-connections': '4'}}})

    def test_encoded_credentials_and_malformed_vmess_types(self):
        for scheme in ('https','socks5'):
            node=proxy_formats.parse(f'{scheme}://user%3Aname:p%40ss%3Aword@example.com:443#test')
            self.assertEqual((node['params']['username'],node['params']['password']),('user:name','p@ss:word'))
        for ident in (True, 1, None):
            uri='vmess://'+base64.b64encode(json.dumps(dict(add='example.com',port=443,id=ident)).encode()).decode()
            with self.assertRaises(ValueError):proxy_formats.parse(uri)
        node=proxy_formats.parse('SOCKS5://example.com:1080')
        self.assertTrue(proxy_formats.share(node,'test').startswith('socks5://'))


class ExternalTests(Fixture, unittest.TestCase):
    def add(self, uri=None, **kw):
        return self.call('api_external_save',dict(uri=uri or examples()[0],**kw))['id']

    def test_ids_names_revisions_and_deletion_leave_nodes_unchanged(self):
        n = self.node(); before=dict(database.get_node(self.db,n))
        e1,e2=self.add(),self.add()
        self.call('api_external_delete',{},e2)
        self.assertGreater(self.add(),e2)
        sid=self.call('api_subscription_save',dict(name='test',external_configuration_ids=[e1]))['id']
        self.call('api_external_save',dict(name='Renamed',revision=1),e1)
        with self.assertRaises(errors.UserError): self.call('api_external_save',dict(name='stale',revision=1),e1)
        row=subscriptions.get(self.db,sid)
        link=base64.b64decode(subscriptions.export(self.db,row['token'],'v2ray')[0]).decode().strip()
        self.assertEqual(proxy_formats.parse(link)['name'],'Renamed')
        self.call('api_external_delete',{},e1)
        self.assertEqual(subscriptions.listing(self.db)['subscriptions'][0]['external_configuration_ids'],[])
        self.assertEqual(dict(database.get_node(self.db,n)),before)
        for table in ('topologies','configurations','rules','jobs','probe_tasks'):
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM '+table).fetchone()[0],0)

    def test_mixed_selection_and_format_counts_with_duplicate_numeric_ids(self):
        n=self.node();self.ready(n)
        t=self.call('api_target_save',dict(uri=ss_uri()))['id']
        topo=self.save(self.graph([n],t));self.settle()
        cid=configurations.members(self.db,topo)[0]['id']
        ids=[self.add(uri,name='same') for uri in examples()]
        self.assertEqual(cid,ids[0])
        self.call('api_config_rename',dict(name='same',previous_name=configurations.members(self.db,topo)[0]['name']),cid)
        sid=self.call('api_subscription_save',dict(name='Mixed',configuration_ids=[cid],external_configuration_ids=ids))['id']
        listing=subscriptions.listing(self.db)
        self.assertEqual(listing['subscriptions'][0]['counts'],dict(clash=10,v2ray=9))
        token=subscriptions.get(self.db,sid)['token']
        clash=subscriptions.export(self.db,token,'clash')[0]
        names=[json.loads(line[4:])['name'] for line in clash.split('proxy-groups:')[0].splitlines() if line.startswith('  - ')]
        self.assertEqual(len(names),len(set(names)))
        self.assertIn('same [E0001]',names)
        self.call('api_subscription_save',dict(enabled=False),sid)
        self.assertIsNone(subscriptions.export(self.db,token,'clash'))
        self.call('api_subscription_save',dict(enabled=True,configuration_ids=[]),sid)
        self.assertEqual(len(subscriptions.listing(self.db)['subscriptions'][0]['external_configuration_ids']),9)

    def test_groups_order_and_invalid_selection_are_atomic(self):
        a,b=self.add(name='A'),self.add(name='B')
        group=self.call('api_group_add',dict(kind='external_configurations',name='Later'))['id']
        self.call('api_external_save',dict(group_id=group,revision=1),b)
        default=database.default_group(self.db,'external_configurations')
        self.call('api_order',dict(groups=[group,default],ids=[b,a]),'external_configurations')
        self.assertEqual([x['id'] for x in self.call('api_configs')['configs']],[b,a])
        sid=self.call('api_subscription_save',dict(name='test',external_configuration_ids=[a,b]))['id']
        self.assertEqual([x['id'] for x in subscriptions.listing(self.db)['configs']],[b,a])
        with self.assertRaises(errors.UserError):
            self.call('api_subscription_save',dict(name='bad',external_configuration_ids=[True]),sid)
        self.assertEqual(subscriptions.get(self.db,sid)['name'],'test')
        self.call('api_group_del',{},group)
        self.assertEqual(self.db.execute('SELECT group_id FROM external_configurations WHERE id=?',(b,)).fetchone()[0],default)
        self.assertEqual(self.db.execute('PRAGMA foreign_key_check').fetchall(),[])
