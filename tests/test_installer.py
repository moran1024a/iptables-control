"""Docker upgrade failures restore the paired image/container and database, using mocks only."""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from test_server import ROOT

DOCKER = r'''#!/usr/bin/env python3
import sys,os,pathlib,json,sqlite3
root=pathlib.Path(os.environ['MOCK_ROOT']);args=sys.argv[1:]
state=root/'containers';data=json.loads(state.read_text())
with (root/'docker.log').open('a') as f:f.write(' '.join(args[:4])+'\n')
def save():state.write_text(json.dumps(data))
def metadata(name):
 config={'Env':['ICTL_DB=/data/ictl.db']}
 result={'Image':'sha256:old-image','Config':config,
         'HostConfig':{'NetworkMode':'default','RestartPolicy':{'Name':'unless-stopped'},'PortBindings':{'8730/tcp':[{'HostIp':'127.0.0.1','HostPort':'8730'}]}},
         'NetworkSettings':{'Networks':{'bridge':{}}},'Mounts':[{'Destination':'/data'}]}
 for section, values in data[name].get('custom',{}).items():
  if isinstance(values,dict):result[section].update(values)
  else:result[section]=values
 return result
if args[0] in ('info','pull'):sys.exit(0)
if args[:2]==['image','inspect']:
 print(json.dumps([{'Config':{'Env':['ICTL_DB=/data/ictl.db']}}]));sys.exit(0)
if args[:2]==['container','inspect']:
 name=args[-1]
 if name not in data:sys.exit(1)
 if '-f' not in args:print(json.dumps([metadata(name)]));sys.exit(0)
 fmt=args[args.index('-f')+1]
 if 'Config.Image' in fmt:print(data[name]['image'])
 elif '.Image' in fmt:print('sha256:old-image')
 elif 'PortBindings' in fmt:print('127.0.0.1|8730')
 elif 'Mounts' in fmt:print('volume|ictl-data|unused|true')
 elif 'Config.Env' in fmt:print('ICTL_DB=/data/ictl.db')
 elif 'RestartCount' in fmt:print(1 if os.environ.get('FAIL_HEALTH') else 0)
 sys.exit(0)
if args[0]=='run':
 if '--rm' in args:
  if '-c' in args:
   code=args[args.index('-c')+1].replace('/data/',str(root/'data')+'/')
   if '.restore' in code and os.environ.get('FAIL_RESTORE'):sys.exit(1)
   sys.argv=['python']+[a.replace('/data/',str(root/'data')+'/') for a in args[args.index('-c')+2:]]
   exec(code)
  sys.exit(0)
 if os.environ.get('FAIL_RUN'):sys.exit(1)
 name=args[args.index('--name')+1];data[name]={'image':args[-1],'running':True};save()
 conn=sqlite3.connect(root/'data/ictl.db');conn.execute('PRAGMA user_version=300');conn.execute("UPDATE example SET value='new'");conn.commit();conn.close();sys.exit(0)
if args[0]=='rename':data[args[2]]=data.pop(args[1]);save();sys.exit(0)
if args[0] in ('stop','start'):
 data[args[1]]['running']=args[0]=='start';save();sys.exit(0)
if args[0]=='rm':data.pop(args[-1],None);save();sys.exit(0)
if args[0]=='logs':
 print('server startup diagnostic');sys.exit(0)
if args[0]=='exec':
 if args[-1]=='health' and os.environ.get('FAIL_HEALTH'):
  print('错误：数据库尚未就绪',file=sys.stderr);sys.exit(1)
 if args[-1]=='health' and os.environ.get('SLOW_HEALTH'):
  count=root/'health-count';n=int(count.read_text()) if count.exists() else 0;count.write_text(str(n+1))
  if n<int(os.environ['SLOW_HEALTH']):print('错误：数据库尚未就绪',file=sys.stderr);sys.exit(1)
 print('ready');sys.exit(0)
sys.exit(1)
'''


class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name);(self.root/'bin').mkdir();(self.root/'data').mkdir()
        self.env={**os.environ,'PATH':str(self.root/'bin')+':'+os.environ['PATH'],'MOCK_ROOT':str(self.root)}
        for name,text in [('docker',DOCKER),('sleep','#!/bin/sh\nexit 0\n')]:
            p=self.root/'bin'/name;p.write_text(text);p.chmod(0o755)
        (self.root/'containers').write_text(json.dumps({'ictl-server':{'image':'ghcr.io/moran1024a/ictl-server:0.6.3','running':True}}))
        c=sqlite3.connect(self.root/'data/ictl.db');c.executescript("PRAGMA user_version=603; CREATE TABLE example(value TEXT);INSERT INTO example VALUES ('old');");c.close()

    def tearDown(self):self.tmp.cleanup()

    def run_install(self,**env):
        return subprocess.run(['bash',str(ROOT/'deploy/install-server.sh')],env={**self.env,**env},capture_output=True,text=True,timeout=15)

    def assert_old(self):
        containers=json.loads((self.root/'containers').read_text())
        self.assertEqual(list(containers),['ictl-server']);self.assertTrue(containers['ictl-server']['running'])
        self.assertTrue(containers['ictl-server']['image'].endswith('0.6.3'))
        c=sqlite3.connect(self.root/'data/ictl.db')
        self.assertEqual(c.execute('PRAGMA user_version').fetchone()[0],603)
        self.assertEqual(c.execute('SELECT value FROM example').fetchone()[0],'old');c.close()

    def test_failed_new_container_recovers_old(self):
        r=self.run_install(FAIL_RUN='1');self.assertNotEqual(r.returncode,0);self.assert_old()
        self.assertTrue(list((self.root/'data').glob('*.bak')))

    def test_health_failure_restores_old_database_after_migration(self):
        r=self.run_install(FAIL_HEALTH='1');self.assertNotEqual(r.returncode,0);self.assert_old()
        self.assertNotIn('volume rm',(self.root/'docker.log').read_text())
        self.assertIn('错误：数据库尚未就绪',r.stderr)
        self.assertIn('server startup diagnostic',r.stderr)
        commands=(self.root/'docker.log').read_text()
        self.assertLess(commands.index('logs --tail 50'),commands.index('rm -f'))

    def test_slow_migration_is_waited_for(self):
        r=self.run_install(SLOW_HEALTH='60');self.assertEqual(r.returncode,0,r.stderr)
        self.assertIn('较大的数据库需要几分钟',r.stdout)
        self.assertEqual((self.root/'health-count').read_text(),'61')

    def test_failed_restore_keeps_old_stopped(self):
        r=self.run_install(FAIL_HEALTH='1',FAIL_RESTORE='1');self.assertNotEqual(r.returncode,0)
        containers=json.loads((self.root/'containers').read_text());self.assertEqual(len(containers),1)
        self.assertFalse(next(iter(containers.values()))['running']);self.assertIn('数据库恢复失败',r.stderr)

    def test_success_removes_only_old_container_and_keeps_backup(self):
        r=self.run_install();self.assertEqual(r.returncode,0,r.stderr)
        containers=json.loads((self.root/'containers').read_text());self.assertEqual(list(containers),['ictl-server'])
        version=json.loads((ROOT/'server/components.json').read_text())['server']
        self.assertEqual(containers['ictl-server']['image'],f'ghcr.io/moran1024a/ictl-server:{version}')
        backup=next((self.root/'data').glob('*.bak'));c=sqlite3.connect(backup)
        self.assertEqual(c.execute('PRAGMA user_version').fetchone()[0],603);c.close()

    def test_releases_before_0_6_0_rc_7_are_refused_untouched(self):
        for old in ('0.5.3', '0.6.0-rc.6'):
            with self.subTest(old=old):
                (self.root/'containers').write_text(json.dumps({'ictl-server':{'image':'ghcr.io/moran1024a/ictl-server:'+old,'running':True}}))
                r=self.run_install();self.assertNotEqual(r.returncode,0);self.assertIn('请先升级到 0.6.5',r.stderr)
                containers=json.loads((self.root/'containers').read_text())
                self.assertEqual(containers,{'ictl-server':{'image':'ghcr.io/moran1024a/ictl-server:'+old,'running':True}})
                self.assertFalse(list((self.root/'data').glob('*.bak')))

    def test_missing_port_value_rejected(self):
        r=subprocess.run(['bash',str(ROOT/'deploy/install-server.sh'),'--port'],env=self.env,capture_output=True,text=True)
        self.assertNotEqual(r.returncode,0);self.assertIn('缺少参数',r.stderr)

    def test_custom_container_is_never_stopped_or_recreated(self):
        cases = [
            {'NetworkSettings': {'Networks': {'proxy': {}}}},
            {'Config': {'Env': ['ICTL_DB=/data/ictl.db', 'CUSTOM=value']}},
            {'Mounts': [{'Destination': '/data'}, {'Destination': '/extra'}]},
            {'HostConfig': {'Memory': 134217728}},
        ]
        for custom in cases:
            with self.subTest(custom=custom):
                data=json.loads((self.root/'containers').read_text())
                data['ictl-server']['custom']=custom
                (self.root/'containers').write_text(json.dumps(data))
                r=self.run_install()
                self.assertNotEqual(r.returncode,0)
                self.assertIn('原服务未停止',r.stderr)
                self.assert_old()
                self.assertNotIn('stop ictl-server',(self.root/'docker.log').read_text())


class AgentInstallerTests(unittest.TestCase):
    def test_passive_rejects_proxy_options_before_install(self):
        for value in ('ss://secret@host:1234','off'):
            result = subprocess.run(['bash',str(ROOT/'deploy/install-agent.sh'),'--proxy',value,'--kind','passive'],
                                    capture_output=True,text=True)
            self.assertNotEqual(result.returncode,0)
            self.assertIn('被动 Agent 支持直连或管理中继',result.stderr)
            self.assertNotIn('secret',result.stderr)

    def test_relay_requires_a_passive_installation_and_valid_address(self):
        for kind, route in (("active", "2:1@192.0.2.1:3322"), ("passive", "https://example.org")):
            result = subprocess.run(["bash", str(ROOT/"deploy/install-agent.sh"), "--relay", route, "--kind", kind],
                                    capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("中继接入参数", result.stderr)

    def test_proxy_preservation_disable_and_install_failure_rollback(self):
        import hashlib
        for kind, scenario, extra, fail in (
            ('active','preserve', [], False), ('active','disable', ['--proxy','off'], False),
            ('active','rollback', ['--proxy','ss://test-secret@proxy:443'], True),
            ('active','setup', ['--proxy','ss://test-secret@proxy:443'], False),
            ('passive','direct', [], False), ('passive','legacy', [], False),
            ('active','legacy', [], False), ('active','legacy', ['--proxy','off'], False),
        ):
            with self.subTest(kind=kind, scenario=scenario), tempfile.TemporaryDirectory() as directory:
                root=Path(directory)
                for name in ('bin','etc','pkg','lib','run','assets'):(root/name).mkdir()
                key='ab'*32
                identity=f'URL=https://old.invalid/sync\nKEY={key}\nAUTO_UPDATE=0\n'
                (root/'etc/agent.conf').write_text(identity)
                (root/'lib/agent-kind').write_text('passive' if scenario=='legacy' else kind)
                original_proxy='{"enabled":true,"password":"saved-secret"}\n'
                if scenario not in ('direct','setup'):
                    (root/'etc/proxy.json').write_text(original_proxy)
                    (root/'pkg/control-client').write_text('previous client')
                (root/'assets/manage.sh').write_text('#!/bin/bash\nexit '+('42' if fail else '0')+'\n')
                (root/'assets/control.sh').write_text('#!/bin/bash\n')
                binary='ictl-active-linux-amd64'
                (root/'assets'/binary).write_text('''#!/bin/bash
echo "$*" >> "$CASE_ROOT/proxy.log"
if [ "$2" = set ]; then
  cat > "$CASE_ROOT/proxy-input"
  touch "$CASE_ROOT/pkg/sslocal"
  printf '{"enabled":true}' > "$CASE_ROOT/etc/proxy.json"
else printf '{"enabled":false}' > "$CASE_ROOT/etc/proxy.json"; fi
''')
                (root/'assets/SHA256SUMS').write_text(''.join(
                    hashlib.sha256((root/'assets'/name).read_bytes()).hexdigest()+'  '+name+'\n'
                    for name in ('manage.sh','control.sh',binary)))
                for name in ('systemctl','nft','ss','conntrack','ip','xz','iptables','iptables-save','iptables-restore'):
                    path=root/'bin'/name;path.write_text('#!/bin/sh\nexit 0\n');path.chmod(0o755)
                for name, value in (('id','0'),('uname','x86_64')):
                    path=root/'bin'/name;path.write_text('#!/bin/sh\necho '+value+'\n');path.chmod(0o755)
                curl=root/'bin/curl'
                curl.write_text('''#!/bin/bash
for arg in "$@"; do
  if [[ "$arg" == https://* ]]; then file="${arg##*/}"; fi
  if [ "${prev:-}" = -o ]; then output="$arg"; fi
  prev="$arg"
done
echo "$file" >> "$CASE_ROOT/downloads"
cp "$CASE_ROOT/assets/$file" "$output"
''');curl.chmod(0o755)
                source=(ROOT/'deploy/install-agent.sh').read_text()
                for path,target in (('/etc/ictl','etc'),('/usr/local/lib/ictl','pkg'),('/var/lib/ictl','lib'),('/run/ictl-manager.lock','run/manager.lock')):
                    source=source.replace(path,str(root/target))
                script=root/'install';script.write_text(source)
                result=subprocess.run(['bash',str(script),'--url','https://new.invalid/sync','--key',key,'--kind',kind]+extra,
                    env={**os.environ,'CASE_ROOT':directory,'PATH':str(root/'bin')+':'+os.environ['PATH']},
                    capture_output=True,text=True,timeout=10)
                self.assertEqual(result.returncode,42 if fail else 0,result.stderr)
                downloads = (root/'downloads').read_text().splitlines()
                self.assertEqual(binary in downloads,kind=='active' and scenario!='legacy')
                if scenario=='legacy':
                    # The stub manager never commits, so rollback files must still be intact.
                    self.assertEqual((root/'etc/proxy.json').read_text(),original_proxy)
                    self.assertEqual((root/'pkg/control-client').read_text(),'previous client')
                    self.assertFalse((root/'proxy.log').exists())
                    continue
                if scenario=='direct':
                    self.assertFalse((root/'etc/proxy.json').exists())
                    self.assertFalse((root/'pkg/control-client').exists())
                    continue
                if scenario=='setup':
                    self.assertEqual((root/'etc/proxy.json').read_text(),'{"enabled":true}')
                    self.assertEqual((root/'proxy-input').read_text(),'ss://test-secret@proxy:443')
                    self.assertNotIn('test-secret',(root/'proxy.log').read_text())
                elif scenario in ('preserve','rollback'):
                    self.assertEqual((root/'etc/proxy.json').read_text(),original_proxy)
                else:
                    self.assertEqual((root/'etc/proxy.json').read_text(),'{"enabled":false}')
                if scenario=='preserve':
                    self.assertFalse((root/'proxy.log').exists())
                    self.assertIn('AUTO_UPDATE=0',(root/'etc/agent.conf').read_text())
                if fail:
                    self.assertFalse((root/'pkg/sslocal').exists())
                    self.assertEqual((root/'etc/agent.conf').read_text(),identity)
                    self.assertEqual((root/'pkg/control-client').read_text(),'previous client')
                    self.assertEqual((root/'proxy-input').read_text(),'ss://test-secret@proxy:443')
                    self.assertNotIn('test-secret',(root/'proxy.log').read_text())

    def test_failed_preparation_restores_identity_and_entry_scripts(self):
        import hashlib
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            for name in ('bin','etc','pkg','lib','run','assets'):(root/name).mkdir()
            key='ab'*32
            original={root/'etc/agent.conf':f'URL=https://old.invalid/sync\nKEY={key}\nAUTO_UPDATE=0\n',
                      root/'pkg/manage.sh':'old manager',root/'pkg/control.sh':'old control'}
            for path,text in original.items():path.write_text(text)
            for name in ('manage.sh','control.sh'):
                (root/'assets'/name).write_text('#!/bin/bash\nexit 42\n')
            (root/'assets/SHA256SUMS').write_text(''.join(hashlib.sha256((root/'assets'/name).read_bytes()).hexdigest()+'  '+name+'\n' for name in ('manage.sh','control.sh')))
            for name in ('systemctl','nft','ss','conntrack'):
                (root/'bin'/name).write_text('#!/bin/sh\nexit 0\n'); (root/'bin'/name).chmod(0o755)
            (root/'bin/id').write_text('#!/bin/sh\necho 0\n'); (root/'bin/id').chmod(0o755)
            (root/'bin/curl').write_text('''#!/bin/bash
for arg in "$@"; do
  if [[ "$arg" == https://* ]]; then file="${arg##*/}"; fi
  if [ "${prev:-}" = -o ]; then output="$arg"; fi
  prev="$arg"
done
cp "$CASE_ROOT/assets/$file" "$output"
'''); (root/'bin/curl').chmod(0o755)
            source=(ROOT/'deploy/install-agent.sh').read_text()
            for path,target in (('/etc/ictl','etc'),('/usr/local/lib/ictl','pkg'),('/var/lib/ictl','lib'),('/run/ictl-manager.lock','run/manager.lock')):
                source=source.replace(path,str(root/target))
            script=root/'install'; script.write_text(source)
            result=subprocess.run(['bash',str(script),'--url','https://new.invalid/sync','--key',key],
                                  env={**os.environ,'CASE_ROOT':directory,'PATH':str(root/'bin')+':'+os.environ['PATH']},capture_output=True,text=True)
            self.assertEqual(result.returncode,42,result.stderr)
            for path,text in original.items():self.assertEqual(path.read_text(),text)
            self.assertFalse(list((root/'lib').glob('install-backup.*')))
