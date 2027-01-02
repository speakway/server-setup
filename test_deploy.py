"""Offline safety and integration tests. python3 -B test_deploy.py"""
import contextlib, importlib.util, io, json, os, tempfile, unittest
from pathlib import Path
from unittest.mock import patch,Mock
spec=importlib.util.spec_from_file_location('deploy',Path(__file__).with_name('server-deploy.py'))
d=importlib.util.module_from_spec(spec)
spec.loader.exec_module(d)

def sample(stage=4):
    return dict(stage=stage,schema=1,zone='example.com',hosts={x:x+'.example.com' for x in d.NAMES},
                email='admin@example.com',images={},edits={},http=False,backup=True,agent=True,
                dns=True,ips={'A':'8.8.8.8'},proxy=False)

class Deploy(unittest.TestCase):
    def setUp(self):
        c=self.ctx=contextlib.ExitStack()
        self.addCleanup(c.close)
        self.root=r=Path(c.enter_context(tempfile.TemporaryDirectory()))
        for item,path in dict(OPT=r,BASE=r/'cfg',STATE=r/'cfg/state.json',DRAFT=r/'code-server/workspace',
                              BACKUPS=r/'backups/server-deploy',UNIT=r/'unit').items():
            c.enter_context(patch.object(d,item,path))
        c.enter_context(patch.object(d,'UID',os.getuid()))
        self.out=io.StringIO()
        c.enter_context(contextlib.redirect_stdout(self.out))
        self.s=sample()
        for k in d.DIRS:
            d.project(k).mkdir(exist_ok=True,parents=True)
        d.BASE.mkdir()
        d.DRAFT.mkdir()
        (d.project('traefik')/'dynamic').mkdir()
        d.set_secrets(self.s,'fake-secret-12345')
    def cfg(self,k):
        return json.loads(d.render(self.s,k)[d.LIVE])['services']
    def test_9(self):
        self.assertEqual(sum(len(self.cfg(k)) for k in d.DIRS),9)
    def test_boundary(self):
        for stage in range(5):
            self.s['stage']=stage
            for k in d.DIRS:
                data=json.dumps(d.render(self.s,k))
                self.assertNotIn('fake-secret',data)
                self.assertNotIn('docker.sock',data)
                self.assertNotIn('privileged',data)
                for row in self.cfg(k).values():
                    for port in row.get('ports',[]):
                        self.assertTrue(port=='443:443' or port.startswith('127.0.0.1:'))
        code=self.cfg('code')['code-server']
        self.assertEqual(code['networks'],['code-web'])
        self.assertEqual(code['user'],'1000:1000')
        self.assertFalse(any('../' in s for s in code['volumes']))
    def test_routing(self):
        for i in range(5):
            r=d.routes(sample(i))['http']['routers']
            self.assertEqual('auth' in r,i>=1)
            self.assertEqual('sub' in r,i==4)
            self.assertEqual('panel' in r,i>=3)
            if i>=3:
                for k in ('code','panel'):
                    self.assertIn('authentik',r[k]['middlewares'])
                    self.assertEqual(r[k+'-outpost']['service'],'auth')
                self.assertEqual('authentik' in r['monitor']['middlewares'],i<4)
        self.assertNotIn('authentik',r['sub']['middlewares'])
        self.assertNotIn('http',d.static(self.s)['entryPoints'])
        self.assertEqual(d.routes(self.s)['tls']['stores']['default']['defaultGeneratedCert']['domain']['main'],'*.example.com')
    def test_secret_mode(self):
        for p in self.root.rglob('*.env'):
            self.assertEqual(p.stat().st_mode&0o777,0o600)
        for k in d.DIRS:
            for body in d.render(self.s,k).values():
                for p in self.root.rglob('*.env'):
                    for line in p.read_text().splitlines():
                        val=line.split("'",2)[1]
                        if len(val)>25:
                            self.assertNotIn(val,body)
    def test_can_reuse(self):
        for k in d.DIRS:
            for name,old in d.render(self.s,k).items():
                self.assertEqual(d.validate(k,name,old,old),old)
    def test_safe_edit(self):
        old=d.render(self.s,'remnawave')['.env']
        self.assertIn("API_INSTANCES='2'",d.validate('remnawave','.env',old,old.replace("INSTANCES='1'","INSTANCES='2'")))
    def test_injection(self):
        for k,attr,v in [('code','privileged',True),('postgres','volumes',['/:/root']),('code','env_file',['/etc/passwd']),
                ('traefik','command',['something']),('code','network_mode','host'),('code','image','unknown'),
                ('remnawave','user','0:0'),('remnawave','mem_limit','\x1b[0m')]:
            old=d.render(self.s,k)[d.LIVE]
            j=json.loads(old)
            next(iter(j['services'].values()))[attr]=v
            with self.assertRaises(d.Problem):
                d.validate(k,d.LIVE,old,json.dumps(j))
        old=d.render(self.s,'code')['.env']
        for line in ['PASSWORD=password\n','DO_NOT_TRACK=1\n','COMPOSE_FILE=file.yaml\n','TZ=UTC\n']:
            with self.assertRaises(d.Problem):
                d.validate('code','.env',old,old+line)
    def test_middleware_removal(self):
        old=d.render(self.s,'traefik')['dynamic/routes.yaml']
        j=json.loads(old)
        j['http']['routers']['code']['middlewares']=[]
        with self.assertRaises(d.Problem):
            d.validate('traefik','dynamic/routes.yaml',old,json.dumps(j))
    def test_reject_symlink(self):
        p=d.DRAFT/'code'
        p.mkdir()
        src=d.project('code')/'secrets.env'
        (p/'.env').symlink_to(src)
        with self.assertRaises(OSError):
            d.draft_read('code','.env')
        (p/'.env').unlink()
        os.link(src,p/'.env')
        with self.assertRaises(d.Problem):
            d.draft_read('code','.env')
        (p/'.env').unlink()
        p.rmdir()
        p.symlink_to(d.project('code'))
        with self.assertRaises(OSError):
            d.draft_read('code','secrets.env')
    def test_cf(self):
        rows=[]
        def cf(host,path,method,obj,hdr):
            if path.startswith('/client/v4/zones?'):
                return {'success':True,'result':[dict(id='id',name='example.com',status='active')]}
            if method=='POST':
                rows.append(obj)
                return dict(success=True,result=obj)
            return dict(success=True,result=[i for i in rows if i['name']==path.split('name=')[1].split('&')[0]])
        with patch.object(d,'api',cf):
            self.assertEqual(len(d.dns_plan(self.s,'token')),5)
            self.assertEqual(rows,[])
            rows.append(dict(type='CNAME',name='code.example.com',content='example.com'))
            with self.assertRaises(d.Problem):
                d.dns_plan(self.s,'token',True)
            self.assertEqual(len(rows),1)
            rows.clear()
            d.dns_plan(self.s,'token',True)
            self.assertEqual(len(rows),5)
            self.assertEqual(d.dns_plan(self.s,'token',True),[])
            rows[0]['content']='8.8.4.4'
            with self.assertRaises(d.Problem):
                d.dns_plan(self.s,'token',True)
            self.assertEqual(len(rows),5)
    def test_enrollment_stop(self):
        with patch.object(d,'admin',return_value=1),patch.object(d,'ak',return_value={'results':[]}) as ak:
            with self.assertRaises(d.Problem):
                d.enroll(self.s)
            self.assertEqual(ak.call_count,1)
    def test_verified_user(self):
        with patch.object(d,'ak',return_value={'user':dict(username='other',is_superuser=True,pk=1)}):
            with self.assertRaises(d.Problem):
                d.admin(self.s)
    def test_mfa_enrollment(self):
        calls=[]
        bindings={}
        def api(s,path,method='GET',payload=None):
            calls.append((path,method,payload))
            if path=='authenticators/totp/':
                return dict(results=[dict(user=dict(pk=2))])
            if path=='policies/bindings/':
                bindings[payload['target']]=dict(payload,negate=False)
                return payload
            if path.startswith('policies/bindings/?target='):
                k=path.split('=')[1]
                return dict(results=[bindings[k]] if k in bindings else [])
            return {}
        def one(s,path,f,value,create=None):
            if 'outposts' in path:
                return dict(pk='op',config={},providers=['100'])
            if 'stages' in path:
                return dict(pk='mf',not_configured_action='skip')
            return dict(pk=value,**(create or {}))
        with patch.object(d,'admin',return_value=2),patch.object(d,'ak',api),patch.object(d,'one',one):
            d.enroll(self.s)
        self.assertEqual(len(bindings),3)
        self.assertTrue(all(x['user']==2 for x in bindings.values()))
        self.assertEqual(calls[-1][2],dict(not_configured_action='deny'))
    def test_rollback(self):
        self.s['workspace']=True
        for name,body in d.render(self.s,'code').items():
            (d.project('code')/name).write_text(body)
            (d.DRAFT/'code').mkdir(exist_ok=True)
            (d.DRAFT/'code'/name).write_text(body.replace('"cpus": 1.0','"cpus": 2.0'))
        with patch.object(d,'ask',return_value='APPLY'),patch.object(d,'private'),patch.object(d,'start',side_effect=[d.Problem('failed'),None]) as start:
            with self.assertRaises(d.Problem):
                d.apply_draft(self.s,'code')
            self.assertEqual(start.call_count,2)
            self.assertEqual(self.s['edits']['code'],{})
    def test_setup_resume(self):
        self.s=sample(0)
        state=self.s
        for name in ['precheck','initialize','layout','taglock','dns_plan','network','database','wait_for','enroll','revoke',
                     'subscription_token','init_workspace','timer','agent_install','status']:
            self.ctx.enter_context(patch.object(d,name))
        self.ctx.enter_context(patch.object(d,'setup_questions',return_value=(state,'secret')))
        self.ctx.enter_context(patch.object(d,'yes',return_value=True))
        self.ctx.enter_context(patch.object(d,'private'))
        self.ctx.enter_context(patch.object(d,'finished_komari',return_value=True))
        calls=[]
        self.ctx.enter_context(patch.object(d,'start',side_effect=lambda s,k: calls.append((s['stage'],k))))
        with patch.object(d,'ask',side_effect=['']):
            with self.assertRaises(d.Problem):
                d.setup()
        self.assertEqual(d.load()['stage'],1)
        self.assertNotIn('remnawave',[k for _,k in calls])
        with patch.object(d,'ask',side_effect=['MFA','']):
            with self.assertRaises(d.Problem):
                d.setup()
        self.assertEqual(d.load()['stage'],3)
        self.assertNotIn('subscription',[k for _,k in calls])
        with patch.object(d,'ask',return_value='READY'):
            d.setup()
        self.assertEqual(d.load()['stage'],4)
        d.agent_install.assert_called_once()
        d.setup()
        d.agent_install.assert_called_once()
    def test_helper_and_loader(self):
        src=Path(__file__).parent
        self.assertEqual(d.digest((src/'server-setup.py').read_bytes()),d.HELPER_SHA)
        self.assertIn(d.HELPER_SHA,(src/'install.sh').read_text())
        self.assertIn(d.digest((src/'server-deploy.py').read_bytes()),(src/'deploy.sh').read_text())
    def test_reenter_prior_to_monitor(self):
        for k in d.DIRS:
            (d.project(k)/d.MANAGED).touch()
        with patch.object(d,'private'),patch.object(d.os,'chown'):
            self.s['stage']=0
            d.layout(self.s)
            (d.project('postgres')/'data/18').mkdir()
            for stage in [1,2,3]:
                self.s['stage']=stage
                d.layout(self.s)
            self.s['stage']=4
            with self.assertRaises(d.Problem):
                d.layout(self.s)
            (d.project('komari')/'data/a.db').touch()
            d.layout(self.s)
    def test_draft_created(self):
        self.s['stage']=2
        with patch.object(d.os,'fchown'),patch.object(d.os,'chown'):
            d.init_workspace(self.s)
            d.init_workspace(self.s)
        self.assertTrue(self.s['workspace'])
        self.assertEqual(list(d.DRAFT.rglob('secrets.env')),[])
        self.assertNotIn('bootstrap.env',d.draft_read('authentik','compose.yaml'))
        for k in d.DIRS:
            for name,body in d.render(sample(4),k).items():
                self.assertEqual(d.draft_read(k,name),body)
    def test_backup(self):
        import sqlite3
        def mockdb(*a,output,timeout):
            output.write(b'dump')
        d.save(self.s)
        p=d.project('komari')/'data'
        p.mkdir()
        con=sqlite3.connect(p/'x.db')
        con.execute('create table a(b int)')
        con.close()
        with patch.object(d,'dc',mockdb),patch.object(d,'private'),patch.object(d,'need',side_effect=lambda ok,msg:None if ok or '备份目录不安全' in msg else self.fail(msg)):
            d.backup(self.s)
        result=next(d.BACKUPS.iterdir())
        self.assertTrue((result/'komari-x.db').is_file())
        self.assertTrue((result/'settings.tar.gz').is_file())
        self.assertEqual(len(list(result.glob('*.dump'))),2)
    def test_loopback_only(self):
        helper=importlib.util.spec_from_file_location('setup',Path(__file__).with_name('server-setup.py'))
        base=importlib.util.module_from_spec(helper)
        helper.loader.exec_module(base)
        self.assertEqual(base.komari_url('http://127.0.0.1:25774'),base.LOCAL_KOMARI)
        for bad in ['http://localhost:25774','http://127.0.0.1:25774.evil.example','http://10.0.0.1','http://127.0.0.1:80']:
            with self.assertRaises(RuntimeError):
                base.komari_url(bad)
        with self.assertRaises(RuntimeError):
            base.komari_register(base.LOCAL_KOMARI,'placeholder','x')
    def test_compose_schema_optional(self):
        schema=os.getenv('COMPOSE_SCHEMA')
        if not schema:
            self.skipTest('Set COMPOSE_SCHEMA for upstream Compose specification checks')
        import jsonschema
        validator=jsonschema.Draft7Validator(json.loads(Path(schema).read_text()))
        for stage in range(5):
            for http in [False,True]:
                s=sample(stage)
                s['http']=http
                for k in d.DIRS:
                    validator.validate(json.loads(d.render(s,k)[d.LIVE]))
if __name__=='__main__':
    unittest.main()
