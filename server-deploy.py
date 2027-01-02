#!/usr/bin/env python3
"""管理机应用部署 0.1.0-rc.1 · 全新安装 · 请先阅读 DEPLOY.md"""
import argparse
import contextlib
import datetime as dt
import difflib
import fcntl
import getpass
import hashlib
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.parse as url
import warnings

OPT = Path('/opt')
BASE = OPT / 'server-deploy'
STATE = BASE / 'state.json'
DRAFT = OPT / 'code-server/workspace'
BACKUPS = OPT / 'backups/server-deploy'
SELF = Path('/root/server-deploy.py')
AGENT_HELPER = BASE / 'server-setup.py'
HELPER_SHA = '0723d013ec38e46e4fe3683e082ca59fc1adec9769a17772bd5589423ea69473'
REPO = 'https://raw.githubusercontent.com/speakway/server-setup/main/'
CF = 'api.cloudflare.com'
TAGS = {'postgres':'postgres:18', 'authentik':'ghcr.io/goauthentik/server:2026.11.1',
        'traefik':'traefik:v3', 'remnawave':'remnawave/backend:3', 'valkey':'valkey/valkey:9-alpine',
        'subscription':'remnawave/subscription-page:latest','komari':'ghcr.io/komari-monitor/komari:latest',
        'code':'ghcr.io/coder/code-server:latest'}
DIRS = dict(postgres='postgres', authentik='authentik', traefik='traefik', remnawave='remnawave',
            subscription='remnawave/subscription', komari='komari-server', code='code-server')
PREFIX = 'app-'
NAMES = ['auth','panel','sub','monitor','code']
NETS = ['auth-db','panel-db','auth-web','panel-web','subscription','sub-web','monitor-web','code-web']
LOG = {'driver':'json-file','options':{'max-size':'10m','max-file':'3'}}
UID = 1000
SERVICE = 'server-deploy-backup'
UNIT = Path('/etc/systemd/system')
LIVE = 'compose.yaml'
LABEL = 'com.speakway.server-deploy'
MANAGED = '.managed'
class Problem(Exception):
    pass

def need(ok,msg):
    if not ok:
        raise Problem(msg)

def say(*s):
    print(*s,flush=True)

def run(*a, data=None, timeout=240, output=None, quiet=False):
    r = subprocess.run(list(map(str,a)), input=data, stdout=output or subprocess.PIPE,
                       stderr=subprocess.PIPE, timeout=timeout)
    if r.returncode and not quiet:
        # Compose、数据库和 HTTP 错误可能包含凭据。不要回显原始异常或输入。
        raise Problem(f'{a[0]} 执行失败（{r.returncode}）。请在 SSH 中检查当前步骤及容器状态。')
    return '' if output or r.returncode else r.stdout.decode().strip()

def write(p,body,uid=None):
    data=body.encode() if isinstance(body,str) else body
    if p.exists() and not p.is_symlink() and uid is None and p.read_bytes()==data:
        p.chmod(0o600)
        return
    with tempfile.NamedTemporaryFile(dir=p.parent,delete=False) as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
        if uid is not None:
            os.fchown(f.fileno(),uid,uid)
    os.replace(f.name,p)

def private(p):
    need(not p.is_symlink() and p.is_dir() and p.stat().st_uid==0 and not p.stat().st_mode & 0o077,
         f'{p} 必须是 root 私有目录。')

def folder(p):
    p.mkdir(mode=0o700,exist_ok=True)
    private(p)

def digest(b):
    return hashlib.sha256(b).hexdigest()

def pretty(x):
    return json.dumps(x,indent=2,ensure_ascii=False)+'\n'

def save(s):
    write(STATE,pretty(s))

def ask(msg,default=''):
    v=input(msg+(f' [{default}]' if default else '')+'\n› ').strip()
    return v or default

def yes(msg,default=True):
    while True:
        v=ask(msg,'Y/n' if default else 'y/N').lower()
        if v in ('y','yes','n','no','y/n'):
            return default if v=='y/n' else v.startswith('y')

def secret(msg):
    need(sys.stdin.isatty(),'请通过交互式 SSH 输入凭据。')
    with warnings.catch_warnings():
        warnings.simplefilter("error",getpass.GetPassWarning)
        x=getpass.getpass(msg+'（隐藏输入） › ').strip()
    need(re.fullmatch(r'[A-Za-z0-9_.~+/=-]{10,4096}',x),'Token 格式异常，请检查后重试。')
    return x

def api(host,path,method='GET',payload=None,headers=None,local=False,empty=False):
    # 固定 API 主机，不跟随重定向，不在 URL 中传递密钥。
    client=(http.client.HTTPConnection('127.0.0.1',19000,timeout=12) if local else
            http.client.HTTPSConnection(host,timeout=25))
    with contextlib.closing(client):
        client.request(method,path,body=json.dumps(payload) if payload is not None else None,
                       headers={'Content-Type':'application/json',**(headers or {})})
        r=client.getresponse()
        b=r.read(4*1024*1024)
        need(200<=r.status<300, f'{host} {method} {path.split("?")[0]} 返回 HTTP {r.status}，请核对权限与配置。')
        return {} if empty else json.loads(b)

def valid_domain(d):
    return len(d)<=253 and '.' in d and all(re.fullmatch('[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?',part)
                                           for part in d.split('.')) and d.split('.')[-1].isalpha()

def public_ip(v,version):
    ip=ipaddress.ip_address(v)
    need(ip.version==version and ip.is_global and not ip.is_multicast,'请输入服务器实际公网地址。')
    return str(ip)

def dns_plan(s,token,perform=False):
    def cf(path,method='GET',obj=None):
        result=api(CF,'/client/v4/zones'+path,method,obj,{'Authorization':'Bearer '+token})
        need(result.get('success'),'Cloudflare API 操作失败。')
        return result['result']
    z=cf('?'+url.urlencode({'name':s['zone']}))
    need(len(z)==1 and z[0]['name']==s['zone'] and z[0]['status']=='active','未找到唯一的已激活目标区域。')
    route='/'+z[0]['id']+'/dns_records'
    todo=[]
    if not s['dns']:
        return todo
    for host in s['hosts'].values():
        records=cf(route+'?'+url.urlencode({'name':host,'per_page':100}))
        need(len(records)<100,'同名解析过多，请手动核对。')
        for row in records:
            need(row['type']!='CNAME',host+' 存在 CNAME，停止以保护原记录。')
            if row['type'] in ('A','AAAA'):
                want=s['ips'].get(row['type'])
                need(want and ipaddress.ip_address(row['content'])==ipaddress.ip_address(want)
                     and row.get('proxied',False)==s['proxy'], host+' 的地址或代理状态冲突，请在 Cloudflare 手动核对。')
        for kind,ip in s['ips'].items():
            if not any(r['type']==kind for r in records):
                todo.append(dict(name=host,type=kind,content=ip,proxied=s['proxy'],ttl=1))
    if perform:
        for row in todo:
            # 仅创建缺失记录。失败后允许基于实际状态重跑，不覆盖和删除记录。
            say('新增 DNS',row['name'],row['type'])
            cf(route,'POST',row)
    return todo

def setup_questions():
    zone=ask('管理机专用 Cloudflare 区域，如 example.com').lower().rstrip('.')
    need(valid_domain(zone),'请输入有效域名，国际化域名请使用 Punycode。')
    email=ask('证书与管理员邮箱')
    need(re.fullmatch(r'[a-zA-Z0-9_.+-]+@[A-Za-z0-9.-]+',email) and valid_domain(email.split('@')[1].lower()),'邮箱格式不正确。')
    hosts={k:k+'.'+zone for k in NAMES}
    say('默认域名',', '.join(hosts.values()))
    if yes('自定义各服务的一级子域名？',False):
        for k in hosts:
            sub=ask(k+' 的主机记录名',k).lower()
            need('.' not in sub and valid_domain(sub+'.'+zone),'每个域名只允许一级子域。')
            hosts[k]=sub+'.'+zone
    need(len(set(hosts.values()))==len(hosts),'各服务域名不能重复。')
    token=secret('仅授权该区域的 Cloudflare Token（区域读取、DNS 编辑）')
    dns=yes('自动创建缺少的独立解析记录？')
    ips={}
    proxy=False
    if dns:
        local=run('ip','-4','route','get','1.1.1.1',quiet=True)
        match=re.search(r'\bsrc ([0-9.]+)',local)
        guess=match[1] if match and ipaddress.ip_address(match[1]).is_global else ''
        ips['A']=public_ip(ask('确认管理机公网 IPv4',guess),4)
        if yes('同时配置 IPv6？',False):
            ips['AAAA']=public_ip(ask('公网 IPv6'),6)
        proxy=yes('开启 Cloudflare 代理？开启后需在 Cloudflare 使用 Full (strict)',False)
    s=dict(schema=1,zone=zone,email=email,hosts=hosts,ips=ips,dns=dns,proxy=proxy,
           http=yes('监听 80 并跳转 HTTPS？',False),backup=yes('每天自动备份数据库和配置并保留 7 天？'),
           agent=yes('Komari 初始化后安装本机 Agent？'),images={},stage=0,edits={})
    rows=dns_plan(s,token)
    say('新装 9 个容器，通配证书 *.'+zone,'。开放 Web 入口', '80、443' if s['http'] else '443')
    say('各域名',hosts,'\n待新增的解析',rows if dns else '跳过，由你管理 A/AAAA')
    say('不会修改 UFW、SSH 或执行系统重启。敏感文件只保存在服务器。')
    need(yes('确认创建上述记录并开始部署？',False),'已取消。')
    return s,token

def project(k):
    return OPT / DIRS[k]

def envfile(mapping):
    for key,v in mapping.items():
        need(re.fullmatch('[A-Z][A-Z0-9_]*',key) and not re.search(r"['\r\n\x00]",str(v)),'不支持的环境变量值。')
    return ''.join(f"{k}='{v}'\n" for k,v in mapping.items())

def set_secrets(s,cf):
    passwords={k:secrets.token_hex(28) for k in ('postgres','authentik','remnawave')}
    def put(k,**values):
        write(project(k)/'secrets.env',envfile(values))
    put('postgres',POSTGRES_PASSWORD=passwords['postgres'])
    put('traefik',CF_DNS_API_TOKEN=cf)
    put('authentik',AUTHENTIK_POSTGRESQL__PASSWORD=passwords['authentik'],AUTHENTIK_SECRET_KEY=secrets.token_hex(48))
    write(project('authentik')/'bootstrap.env',envfile(dict(AUTHENTIK_BOOTSTRAP_PASSWORD=secrets.token_hex(20),
          AUTHENTIK_BOOTSTRAP_TOKEN=secrets.token_hex(30),AUTHENTIK_BOOTSTRAP_EMAIL=s['email'])))
    put('remnawave',DATABASE_URL='postgresql://remnawave:'+passwords['remnawave']+'@postgres:5432/remnawave',
        APP_SECRET=secrets.token_hex(32),METRICS_PASS=secrets.token_hex(24),WEBHOOK_SECRET_HEADER=secrets.token_hex(32))
    put('code',PASSWORD=secrets.token_hex(20))
    write(project('traefik')/'acme.json','')

def cred(k,name,file='secrets.env'):
    path=project(k)/file
    need(not path.is_symlink() and path.is_file() and not path.stat().st_mode & 0o077,'请核对 root 密钥文件权限。')
    return dict(line.split('=',1) for line in path.read_text().splitlines())[name].strip("'")

def taglock(s,k):
    if k in s['images']:
        return
    image=TAGS[k]
    say('拉取并锁定镜像',image)
    run('docker','pull',image,timeout=1200)
    ref=run('docker','image','inspect','--format','{{index .RepoDigests 0}}',image)
    need(re.fullmatch(r'[a-z0-9./_-]+@sha256:[0-9a-f]{64}',ref),'未获取到镜像摘要。')
    s['images'][k]=ref
    save(s)

def routes(s):
    stage=s['stage']
    hosts=s['hosts']
    mw={'authentik':{'forwardAuth':{'address':'http://authentik-server:9000/outpost.goauthentik.io/auth/traefik',
                                      'trustForwardHeader':True}},
        'browser':{'headers':{'contentTypeNosniff':True,'referrerPolicy':'no-referrer'}}}
    routers={}
    services={}
    for name,addr,when in [('auth','authentik-server:9000',1),('panel','remnawave:3000',3),
                           ('code','code-server:8080',3),('monitor','komari:25774',3),
                           ('sub','remnawave-sub-page:3010',4)]:
        if stage<when:
            continue
        rule='Host('+chr(96)+hosts[name]+chr(96)+')'
        protected=name in ('panel','code') or (name=='monitor' and stage<4)
        if protected:
            routers[name+'-outpost']=dict(rule=rule+' && PathPrefix('+chr(96)+'/outpost.goauthentik.io/'+chr(96)+')',
                                          priority=200,service='auth',entryPoints=['https'],tls={})
        routers[name]=dict(rule=rule,priority=10,service=name,entryPoints=['https'],tls={},
                           middlewares=['browser']+(['authentik'] if protected else []))
        services[name]={'loadBalancer':{'servers':[{'url':'http://'+addr}]}}
    return dict(tls={'stores':{'default':{'defaultGeneratedCert':{'resolver':'le',
                    'domain':{'main':'*.'+s['zone']}}}}},
                http=dict(routers=routers,services=services,middlewares=mw))

def static(s):
    entry={'https':{'address':':443'}}
    if s['http']:
        entry['http']={'address':':80','http':{'redirections':{'entryPoint':{'to':'https','scheme':'https'}}}}
    return dict(entryPoints=entry,providers={'file':{'directory':'/etc/traefik/dynamic','watch':True}},
                certificatesResolvers={'le':{'acme':{'email':s['email'],'storage':'/acme.json',
                    'dnsChallenge':{'provider':'cloudflare'}}}},log={'level':'INFO'},api={'dashboard':False})

def health(argv):
    return dict(test=['CMD',*argv],interval='10s',timeout='5s',retries=12,start_period='30s')

def render(s,k):
    # JSON 是 YAML 的子集。固定结构保证受限草稿无需执行不可信 YAML 构造器。
    files={}
    sv={}
    conf={}
    compose={'services':sv}
    hosts=s['hosts']
    def service(name,img,networks,secure=True,**kw):
        v=dict(image=s['images'].get(img,TAGS[img]),restart='unless-stopped',logging=LOG,
               env_file=['.env']+(['secrets.env'] if secure else []),**kw)
        if networks:
            v['networks']=networks
            for net in networks:
                compose.setdefault('networks',{})[net]={'external':True,'name':PREFIX+net}
        sv[name]=v
        return v
    if k=='postgres':
        conf.update(TZ='UTC',POSTGRES_USER='postgres',POSTGRES_DB='postgres')
        service('postgres',k,['panel-db','auth-db'],volumes=['./data:/var/lib/postgresql'],shm_size='512mb',
                healthcheck=health(['pg_isready','-U','postgres','-h','127.0.0.1']))
    elif k=='authentik':
        conf.update(AUTHENTIK_POSTGRESQL__HOST='postgres',AUTHENTIK_POSTGRESQL__NAME='authentik',
                    AUTHENTIK_POSTGRESQL__USER='authentik',AUTHENTIK_ERROR_REPORTING__ENABLED='false')
        volumes=['./data:/data','./templates:/templates']
        service('authentik-server',k,['auth-web','auth-db'],command=['server'],volumes=volumes,
                ports=['127.0.0.1:19000:9000'])
        worker=service('authentik-worker',k,['auth-db'],command=['worker'],volumes=volumes)
        if s['stage']<2:
            worker['env_file'].append('bootstrap.env')
    elif k=='remnawave':
        conf.update(APP_PORT=3000,METRICS_PORT=3001,API_INSTANCES=1,REDIS_SOCKET='/var/run/valkey/valkey.sock',
                    PANEL_DOMAIN=hosts['panel'],FRONT_END_DOMAIN=hosts['panel'],SUB_PUBLIC_DOMAIN=hosts['sub'],
                    METRICS_USER='admin',IS_TELEGRAM_NOTIFICATIONS_ENABLED='false',WEBHOOK_ENABLED='false')
        compose['volumes']={'valkey-socket':{}}
        sock=['valkey-socket:/var/run/valkey']
        v=service('valkey','valkey',[],False,network_mode='none',volumes=sock,
            command=['valkey-server','--save','','--appendonly','no','--port','0','--unixsocket',conf['REDIS_SOCKET'],
                     '--unixsocketperm','777','--maxmemory-policy','noeviction'],
            healthcheck=health(['valkey-cli','-s',conf['REDIS_SOCKET'],'ping']))
        del v['env_file']
        service('remnawave',k,['panel-web','panel-db','subscription'],volumes=sock,
            ulimits={'nofile':{'soft':1048576,'hard':1048576}},
            depends_on={'valkey':{'condition':'service_healthy'}},
            healthcheck=health(['curl','-f','http://localhost:3001/health']))
    elif k=='subscription':
        conf.update(APP_PORT=3010,REMNAWAVE_PANEL_URL='http://remnawave:3000',TRUST_PROXY='1')
        service('remnawave-sub-page',k,['sub-web','subscription'])
    elif k=='komari':
        conf.update(TZ='UTC')
        service('komari',k,['monitor-web'],False,volumes=['./data:/app/data'],ports=['127.0.0.1:25774:25774'])
    elif k=='code':
        conf.update(TZ='UTC',DO_NOT_TRACK='1')
        service('code-server',k,['code-web'],user='1000:1000',init=True,cpus=1.0,mem_limit='1g',pids_limit=256,
                security_opt=['no-new-privileges:true'],cap_drop=['ALL'],
                volumes=['./config:/home/coder/.config','./local:/home/coder/.local','./workspace:/workspace'],
                command=['--bind-addr','0.0.0.0:8080','--auth','password','--disable-telemetry',
                         '--disable-proxy','/workspace'])
    elif k=='traefik':
        conf.update(TZ='UTC')
        files['traefik.yaml']=pretty(static(s))
        files['dynamic/routes.yaml']=pretty(routes(s))
        service('traefik',k,['auth-web','panel-web','sub-web','monitor-web','code-web'],
                ports=['443:443']+(['80:80'] if s['http'] else []),
                volumes=['./traefik.yaml:/etc/traefik/traefik.yaml:ro',
                         './dynamic:/etc/traefik/dynamic:ro','./acme.json:/acme.json'])
    else:
        raise Problem('项目名称无效。')
    files[LIVE]=pretty(compose)
    files['.env']=envfile(conf)
    for name,body in s['edits'].get(k,{}).items():
        if name==LIVE:
            # 只继承经审核的资源字段，更新镜像、阶段或令牌时始终使用脚本内置拓扑。
            for key,unit in json.loads(body)['services'].items():
                for attr in ('cpus','mem_limit','pids_limit','logging'):
                    if attr in unit:
                        sv[key][attr]=unit[attr]
            files[LIVE]=pretty(compose)
        elif name=='dynamic/routes.yaml':
            r=routes(s)
            r['http']['middlewares']['browser']=json.loads(body)['http']['middlewares']['browser']
            files[name]=pretty(r)
        else:
            files[name]=body
    return files

def dc(k,*args,**kw):
    return run('docker','compose','--project-name',PREFIX+k,'--project-directory',project(k),
               '--env-file',project(k)/'.env','-f',project(k)/LIVE,*args,**kw)

def start(s,k,force=False):
    say('启动并检查',k)
    for name,body in render(s,k).items():
        write(project(k)/name,body)
    dc(k,'config','--quiet')
    dc(k,'up','-d','--wait','--wait-timeout','210',*(['--force-recreate'] if force else []),timeout=480)

def database(s):
    def sql(text):
        return dc('postgres','exec','-T','postgres','psql','-X','-qAt','-v','ON_ERROR_STOP=1','-U','postgres',
                  '-d','postgres',data=(text+'\n').encode())
    for name,pw in [('authentik',cred('authentik','AUTHENTIK_POSTGRESQL__PASSWORD')),
                    ('remnawave',url.urlsplit(cred('remnawave','DATABASE_URL')).password)]:
        need(re.fullmatch('[a-f0-9]{56}',pw),'数据库凭据异常。')
        if not sql(f"SELECT 1 FROM pg_roles WHERE rolname='{name}';"):
            sql(f"CREATE ROLE {name} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD '{pw}';")
        if not sql(f"SELECT 1 FROM pg_database WHERE datname='{name}';"):
            sql(f'CREATE DATABASE {name} OWNER {name} ENCODING \'UTF8\';')
        sql(f"REVOKE ALL ON DATABASE {name} FROM PUBLIC; GRANT CONNECT ON DATABASE {name} TO {name}; "
            f"ALTER DATABASE {name} SET timezone TO 'UTC';")
    sql('REVOKE CONNECT ON DATABASE postgres, template1 FROM PUBLIC;')

def network(name):
    net=PREFIX+name
    fmt='{{ index .Labels "'+LABEL+'" }}'
    if not run('docker','network','inspect',net,quiet=True):
        run('docker','network','create','--label',LABEL+'=1',net)
    need(run('docker','network','inspect','--format',fmt,net)=='1','同名网络未受管理，保留原状。')

def wait_for(fn,what,seconds=150):
    until=time.monotonic()+seconds
    while True:
        try:
            if fn():
                return
        except (Problem,OSError,http.client.HTTPException,ValueError):
            pass
        need(time.monotonic()<until,what+' 尚未就绪，请检查容器状态后重跑 setup。')
        time.sleep(3)

def probe(host,path='/',expected=(200,301,302,303,307,308)):
    out=run('curl','-q','--noproxy','*','--resolve',host+':443:127.0.0.1',
            '-so','/dev/null','-w','%{http_code}','--max-time','8','https://'+host+path,quiet=True)
    return out in map(str,expected)

def ak(s,route,method='GET',payload=None):
    token=cred('authentik','AUTHENTIK_BOOTSTRAP_TOKEN','bootstrap.env')
    return api('authentik','/api/v3/'+route,method,payload,{'Host':s['hosts']['auth'],
               'X-Forwarded-Proto':'https','Authorization':'Bearer '+token},True,method=='DELETE')

def admin(s):
    user=ak(s,'core/users/me/')['user']
    need(user['username']=='akadmin' and user['is_superuser'],'管理员初始化没有完成。')
    return user['pk']

def one(s,path,field,value,create=None):
    page=ak(s,path+'?page_size=100')
    rows=[row for row in page['results'] if row.get(field)==value]
    need(len(rows)<=1 and not page['pagination'].get('next'),'Authentik 返回多条同名或分页记录，请核对。')
    if rows:
        return rows[0]
    need(create is not None,'Authentik 找不到 '+str(value))
    return ak(s,path,'POST',{field:value,**create})

def enroll(s):
    uid=admin(s)
    need(any(d['user']['pk']==uid for d in ak(s,'authenticators/totp/')['results']),
         '尚未确认 akadmin 已绑定 TOTP，保持面板与编辑器关闭。请绑定后重试。')
    def flow(slug):
        return one(s,'flows/instances/','slug',slug)['pk']
    allow=flow('default-provider-authorization-implicit-consent')
    end=flow('default-provider-invalidation-flow')
    ids=[]
    for item in ('panel','code','monitor'):
        host='https://'+s['hosts'][item]
        slug='server-'+item
        p=one(s,'providers/proxy/','name',slug,dict(mode='forward_single',external_host=host,
                authorization_flow=allow,invalidation_flow=end))
        need(p['external_host'].rstrip('/')==host and p['mode']=='forward_single' and
             not p.get('skip_path_regex'),'同名代理与计划不一致，已停止。')
        a=one(s,'core/applications/','slug',slug,dict(name=slug,provider=p['pk']))
        need(a['provider']==p['pk'],'同名应用绑定的提供方不匹配。')
        bindings=ak(s,'policies/bindings/?target='+str(a['pk']))
        if not bindings['results']:
            ak(s,'policies/bindings/','POST',dict(target=a['pk'],user=uid,order=0,enabled=True))
        check=ak(s,'policies/bindings/?target='+str(a['pk']))['results']
        need(len(check)==1 and check[0]['user']==uid and check[0]['enabled'] and not check[0]['negate'],
             '无法验证应用仅允许管理员访问。')
        ids.append(p['pk'])
    out=one(s,'outposts/instances/','managed','goauthentik.io/outposts/embedded')
    cfg=out['config']
    cfg['authentik_host']='https://'+s['hosts']['auth']
    ak(s,'outposts/instances/'+str(out['pk'])+'/','PATCH',
       dict(config=cfg,providers=sorted(set(out['providers']+ids))))
    stage=one(s,'stages/authenticator/validate/','name','default-authentication-mfa-validation')
    if stage['not_configured_action']!='deny':
        ak(s,'stages/authenticator/validate/'+str(stage['pk'])+'/','PATCH',dict(not_configured_action='deny'))


def agent_install():
    config=OPT/'komari/config.json'
    if os.path.lexists(config) or os.path.lexists(UNIT/'komari-agent.service'):
        say('已存在 Agent，保留原有配置。请核对其上报地址和在线状态。')
        return
    if not AGENT_HELPER.is_file() or digest(AGENT_HELPER.read_bytes())!=HELPER_SHA:
        body=subprocess.run(['curl','-q','-fsSL','--proto','=https','--proto-redir','=https','--max-time','60',
                             REPO+'server-setup.py?sha256='+HELPER_SHA],capture_output=True,timeout=70)
        need(body.returncode==0 and digest(body.stdout)==HELPER_SHA,'Agent 辅助脚本校验失败，已停止。')
        write(AGENT_HELPER,body.stdout)
    say('请在 Komari 添加本机，复制该节点 Token。下方调用独立的 Agent 安装流程。')
    result=subprocess.run([sys.executable,str(AGENT_HELPER),'komari','http://127.0.0.1:25774'])
    need(result.returncode==0,'Agent 安装未完成，可重跑 setup。')

def precheck(fresh):
    need(os.geteuid()==0,'请以 root 执行。')
    need(shutil.which('docker') and shutil.which('curl') and shutil.which('ip') and shutil.which('systemctl'),
         '请先完成系统初始化并安装 Docker、curl、iproute2 与 systemd。')
    need(not OPT.is_symlink() and OPT.stat().st_uid==0 and not OPT.stat().st_mode & 0o022,'请检查 /opt 权限。')
    say('Docker',run('docker','version','--format','{{.Server.Version}}'),'Compose',run('docker','compose','version','--short'))
    need('--wait-timeout' in run('docker','compose','up','--help'),'请更新 Docker Compose 插件。')
    avail=shutil.disk_usage(OPT).free//(1024**3)
    say('磁盘可用', avail,'GiB')
    if fresh:
        need(avail>=20,'新装建议预留至少 20 GiB 空间。')
        for name in set(i.split('/')[0] for i in DIRS.values()):
            need(not os.path.lexists(OPT/name),f'/opt/{name} 已存在，脚本只支持全新部署。')
        need(not os.path.lexists(BASE) and not os.path.lexists(BACKUPS),'安装或备份目录已存在，拒绝覆盖。')
        for suffix in ('.service','.timer'):
            need(not os.path.lexists(UNIT/(SERVICE+suffix)),'发现同名备份单元，保留原配置。')
        seen=run('docker','ps','-a','--format','{{.Label "com.docker.compose.project"}}').splitlines()
        need(not set(seen).intersection(PREFIX+k for k in DIRS),'检测到同名 Compose 项目。')
        networks=run('docker','network','ls','--format','{{.Name}}').splitlines()
        need(not set(networks).intersection(PREFIX+n for n in NETS),'检测到同名网络。')
        for port in [443,19000,25774,80]:
            try:
                with socket.socket() as sock:
                    sock.bind(('0.0.0.0',port))
            except OSError:
                need(port==80,'端口被占用 '+str(port))
                say('80 已占用，请不要启用 HTTP 跳转。')
    say('基础检查完成。')

def initialize(s,token):
    # 先原子写入私有安装计划。中断时不接管来源不明的目录。
    with tempfile.TemporaryDirectory(dir=OPT) as tmp:
        t=Path(tmp)
        write(t/'init-token',token)
        write(t/'state.json',pretty(s))
        os.rename(t,BASE)

def layout(s):
    for k in DIRS:
        p=project(k)
        if not os.path.lexists(p):
            need(s['stage']==0 and (BASE/'init-token').exists(),'缺少既有项目目录，拒绝重新创建 '+str(p))
            p.mkdir(mode=0o700)
            write(p/MANAGED,'1\n')
        private(p)
        need((p/MANAGED).is_file(),'目录不属于本脚本 '+str(p))
    if (BASE/'init-token').exists():
        # 未启动任何容器时可重新完成初始化。
        need(not s['images'] and s['stage']==0,'初始状态异常。')
        set_secrets(s,(BASE/'init-token').read_text())
        (BASE/'init-token').unlink()
    folder(project('traefik')/'dynamic')
    for k,sub in [('authentik','data'),('authentik','templates'),('code','workspace'),('code','config'),('code','local')]:
        p=project(k)/sub
        if not os.path.lexists(p):
            p.mkdir(mode=0o700)
            os.chown(p,UID,UID)
        need(not p.is_symlink() and p.is_dir() and p.stat().st_uid==UID,'应用目录权限异常 '+str(p))
    for k in ['postgres','komari']:
        p=project(k)/'data'
        if s['stage']>=(1 if k=='postgres' else 4):
            need(p.is_dir() and not p.is_symlink() and any(p.iterdir()),'已有数据目录丢失，请先恢复 '+k)
        else:
            p.mkdir(mode=0o700,exist_ok=True)
        need(not p.is_symlink(),'拒绝使用链接数据目录。')

def revoke(s):
    boot=project('authentik')/'bootstrap.env'
    if not boot.exists():
        return
    # worker 已经移除引导环境变量；若停在撤销后，确认原密钥失效才清理。
    try:
        ak(s,'core/tokens/authentik-bootstrap-token/','DELETE')
    except Problem as e:
        if 'HTTP 401' not in str(e) and 'HTTP 403' not in str(e):
            raise
    try:
        admin(s)
    except Problem as e:
        if 'HTTP 401' in str(e) or 'HTTP 403' in str(e):
            boot.unlink()
            return
        raise
    raise Problem('引导 Token 仍可使用，请核对 Authentik 状态。')

def finished_komari():
    try:
        with contextlib.closing(http.client.HTTPConnection('127.0.0.1',25774,timeout=6)) as conn:
            conn.request('GET','/api/public')
            r=conn.getresponse()
            return r.status==200 and isinstance(json.loads(r.read(1024*1024)).get('data'),dict)
    except (ValueError,AttributeError,OSError,http.client.HTTPException):
        return False

def subscription_token():
    raw=secret('Remnawave 设置 → API Tokens，为订阅页创建专用 Token')
    response=dc('remnawave','exec','-T','remnawave','curl','-fsS','--max-time','10','-K','-',
                '-H','X-Forwarded-Proto: https','-H','X-Forwarded-For: 127.0.0.1',
                'http://127.0.0.1:3000/api/system/stats',
                data=('header = "Authorization: Bearer '+raw+'"\n').encode(),quiet=True)
    need(response.startswith('{') and 'response' in json.loads(response),'面板 API 校验失败，请检查 Token、统计读取权限及面板版本。')
    write(project('subscription')/'secrets.env',envfile(dict(REMNAWAVE_API_TOKEN=raw)))

def setup():
    fresh=not STATE.exists()
    precheck(fresh)
    if fresh:
        s,token=setup_questions()
        if s['http']:
            with socket.socket() as sock:
                sock.bind(('0.0.0.0',80))
        initialize(s,token)
    else:
        s=load()
        say('继续部署',s['zone'],'阶段',s['stage'])
        need(yes('按已保存的计划检查并启动服务？',False),'已取消。')
        if s['stage']==4 and s.get('workspace'):
            for k in DIRS:
                for name,body in render(s,k).items():
                    p=project(k)/name
                    need(not p.is_symlink() and p.is_file() and p.read_text()==body,
                         '正式配置已被外部修改，拒绝覆盖 '+str(p))
    layout(s)
    for k in TAGS:
        taglock(s,k)
    for name in NETS:
        network(name)
    dns_plan(s,cred('traefik','CF_DNS_API_TOKEN'),True)
    start(s,'postgres')
    database(s)
    start(s,'authentik')
    if s['stage']==0:
        wait_for(lambda:admin(s),'Authentik 引导账号',300)
        s['stage']=1
        save(s)
    start(s,'traefik')
    hosts=s['hosts']
    say('等待本机 HTTPS 和通配证书就绪。')
    wait_for(lambda:probe(hosts['auth'],'/-/health/ready/'),'Authentik HTTPS 或 TLS 证书',240)
    if s['stage']==1:
        say('请访问 https://'+hosts['auth'],'用 akadmin 登录，在用户设置中添加 TOTP 并备份恢复方式。')
        say('初始密码保存在 /opt/authentik/bootstrap.env，可在另一个 root SSH 终端查看 AUTHENTIK_BOOTSTRAP_PASSWORD。')
        say('请更改初始密码，在无痕窗口确认能用新密码和 TOTP 登录。接下来会拒绝没有 MFA 设备的用户。')
        need(ask('验证成功后输入 MFA，其他输入暂停')=='MFA','已暂停，重跑 setup 可继续。')
        enroll(s)
        s['stage']=2
        save(s)
        start(s,'authentik')
    if s['stage']==2:
        revoke(s)
    if not s.get('workspace'):
        init_workspace(s)
    for k in ['remnawave','code','komari']:
        start(s,k)
    if s['stage']==2:
        s['stage']=3
        save(s)
        start(s,'traefik')
    if s['stage']==3:
        for name in ('panel','code','monitor'):
            wait_for(lambda:probe(hosts[name],expected=(302,303,307,401,403)),name+' 前置认证',90)
        say('通过 Authentik 打开 https://'+hosts['panel']+' 创建面板管理员。')
        say('打开 https://'+hosts['monitor']+' 完成 Komari 首次安装，使用本地 SQLite，设置管理员密码。')
        say('编辑器 https://'+hosts['code']+' 还需要 /opt/code-server/secrets.env 中的 PASSWORD。')
        need(ask('确认 Komari 已创建管理员。输入 READY 后将允许外部 Agent 直连监控域名，由 Komari 自身认证')=='READY',
             '已暂停，监控仍有前置认证。')
        need(finished_komari(),'未能验证 Komari 初始化，保留前置认证。')
        if not (project('subscription')/'secrets.env').exists():
            subscription_token()
        start(s,'subscription')
        if s['agent']:
            agent_install()
        # Traefik 就绪后才记录完成。若在这一步退出，下次先恢复带保护的路由。
        start(dict(s,stage=4),'traefik')
        s['stage']=4
        save(s)
    else:
        start(s,'subscription')
    if s['backup']:
        timer()
    say('配置完成。请验证订阅拉取、监控上报和面板登录。请勿把密钥粘贴到编辑器草稿。')
    status(s)

def init_workspace(s):
    # 编辑器只能写入草稿。绝不把可写工作区当作 root 的 Compose 项目或备份来源。
    if s.get('workspace'):
        return
    need(not any(DRAFT.iterdir()),'工作区非空，拒绝覆盖。请先移走草稿。')
    # 在只有 root 可访问的同级目录中构建最终模板，挂载前一次性替换空工作区。
    with tempfile.TemporaryDirectory(dir=DRAFT.parent) as tmp:
        for k in DIRS:
            for name, body in render(dict(s,stage=4),k).items():
                p=Path(tmp)/k/name
                p.parent.mkdir(parents=True,mode=0o700,exist_ok=True)
                write(p,body,UID)
        for parent,_,_ in os.walk(tmp,topdown=False):
            os.chown(parent,UID,UID)
        os.replace(tmp,DRAFT)
    s['workspace']=True
    save(s)

def draft_read(k,name):
    # 所有组件逐级 openat，不跨软链接，不读取硬链接、设备、管道或超大文件。
    with contextlib.ExitStack() as stack:
        def opened(*args,**kw):
            fd=os.open(*args,**kw)
            stack.callback(os.close,fd)
            return fd
        flags=os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK
        parent=opened(DRAFT,flags|os.O_DIRECTORY)
        for part in (k,*Path(name).parts[:-1]):
            parent=opened(part,flags|os.O_DIRECTORY,dir_fd=parent)
        fd=opened(Path(name).name,flags,dir_fd=parent)
        st=os.fstat(fd)
        need(stat.S_ISREG(st.st_mode) and st.st_uid==UID and st.st_nlink==1 and st.st_size<=65536,
             '拒绝非普通文件、硬链接或超大草稿。')
        b=os.read(fd,65537)
        need(len(b)<=65536,'草稿太大。')
        return b.decode()

def env_update(k,old,new):
    def parse(txt):
        vals={}
        for line in txt.splitlines():
            if not line.strip() or line.startswith('#'):
                continue
            m=re.fullmatch(r"([A-Z][A-Z0-9_]*)=(?:'([^']*)'|([^'\s]+))",line)
            need(m and m[1] not in vals,'请检查变量格式和重复项。')
            vals[m[1]]=m[2] if m[2] is not None else m[3]
        return vals
    a,b=parse(old),parse(new)
    allowed={'remnawave':{'API_INSTANCES':'[1-4]','METRICS_USER':'[a-zA-Z0-9_-]{1,32}'},
             'subscription':{'TRUST_PROXY':'[12]'},'code':{'DO_NOT_TRACK':'[01]'},
             'authentik':{'AUTHENTIK_ERROR_REPORTING__ENABLED':'true|false'}}
    need(a.keys()==b.keys(),'不允许新增或删除变量。敏感配置由 SSH 单独管理。')
    for key in a:
        if b[key]!=a[key]:
            need(re.fullmatch(allowed.get(k,{}).get(key,'(?!)'),b[key]),'不支持更改此变量或值超出范围。')
    return envfile({key:b[key] for key in a})

def strict_json(txt):
    def unique(pairs):
        obj=dict(pairs)
        need(len(obj)==len(pairs),'不允许同名配置项。')
        return obj
    return json.loads(txt,object_pairs_hook=unique)

def validate(k,name,old,new):
    if name=='.env':
        return env_update(k,old,new)
    a,b=map(strict_json,(old,new))
    if name==LIVE:
        for key,unit in a['services'].items():
            row=b['services'][key]
            if 'cpus' in row:
                need(type(row['cpus']) in (int,float) and 0.25<=row['cpus']<=4,'CPU 限制应在 0.25 到 4 核之间。')
                unit['cpus']=row['cpus']
            if 'mem_limit' in row:
                need(re.fullmatch(r'(?:[1-6]g|(?:[5-9][0-9]{2}|[1-5][0-9]{3})m)',row['mem_limit']),'内存限制超出范围。')
                unit['mem_limit']=row['mem_limit']
            if 'pids_limit' in row:
                need(type(row['pids_limit']) is int and 128<=row['pids_limit']<=1024,'进程数限制超出范围。')
                unit['pids_limit']=row['pids_limit']
            opts=row['logging']['options']
            need(re.fullmatch(r'([1-9][0-9]?|100)m',opts['max-size']) and
                 re.fullmatch(r'[1-9]',opts['max-file']),'日志大小或份数超出范围。')
            unit['logging']['options'].update({'max-size':opts['max-size'],'max-file':opts['max-file']})
    elif name=='traefik.yaml':
        level=b['log']['level']
        need(level in ('INFO','WARN','ERROR'),'仅支持 INFO、WARN 和 ERROR。')
        a['log']['level']=level
    elif name=='dynamic/routes.yaml':
        h=b['http']['middlewares']['browser']['headers']
        target=a['http']['middlewares']['browser']['headers']
        if 'stsSeconds' in h:
            need(type(h['stsSeconds']) is int and 0<=h['stsSeconds']<=31536000,'HSTS 时间无效。')
            target['stsSeconds']=h['stsSeconds']
        if 'referrerPolicy' in h:
            need(h['referrerPolicy'] in ('no-referrer','same-origin','strict-origin'),'引荐策略无效。')
            target['referrerPolicy']=h['referrerPolicy']
    need(json.dumps(a,sort_keys=True)==json.dumps(b,sort_keys=True),
         '发现非授权修改。镜像、挂载、命令、身份验证、网络和密钥引用仅允许 root 管理。')
    return pretty(a)

def timestamp():
    return dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')

def apply_draft(s,k):
    need(s['stage']==4 and s.get('workspace'),'请先完成 setup。')
    old=render(s,k)
    new={}
    for name,body in old.items():
        need((project(k)/name).read_text()==body,'正式配置已被外部修改，请先人工核对。')
        new[name]=validate(k,name,body,draft_read(k,name))
    if new==old:
        say('无变更。')
        return
    for name in old:
        say(''.join(difflib.unified_diff(old[name].splitlines(True),new[name].splitlines(True),
                                         fromfile=k+'/'+name,tofile='草稿/'+name)))
    need(ask('输入 APPLY 发布以上变更，会重建该项目容器并短时中断服务')=='APPLY','已取消。')
    prev=s['edits'].get(k,{})
    folder(BASE/'history')
    write(BASE/'history'/(timestamp()+'-'+k+'.json'),pretty(old))
    s['edits'][k]=new
    try:
        start(s,k,True)
        save(s)
    except BaseException:
        say('应用失败，正在恢复原配置。')
        s['edits'][k]=prev
        start(s,k,True)
        raise
    say('正式配置已更新。')

def timer():
    unit='''[Unit]
Description=Back up management databases and private settings
After=docker.service
[Service]
Type=oneshot
UMask=0077
ExecStart=/usr/bin/python3 /root/server-deploy.py backup
'''
    clock='''[Unit]
Description=Daily management backup
[Timer]
OnCalendar=*-*-* 03:15:00 UTC
RandomizedDelaySec=10m
Persistent=true
[Install]
WantedBy=timers.target
'''
    for suffix,body in [('.service',unit),('.timer',clock)]:
        p=UNIT/(SERVICE+suffix)
        need(not os.path.lexists(p) or (not p.is_symlink() and p.read_text()==body),'备份定时器冲突。')
        write(p,body)
        p.chmod(0o644)
    run('systemctl','daemon-reload')
    run('systemctl','enable','--now',SERVICE+'.timer')

def backup(s):
    need(s['stage']==4,'请先完成 setup。')
    parent=BACKUPS.parent
    parent.mkdir(mode=0o700,exist_ok=True)
    need(not parent.is_symlink() and parent.stat().st_uid==0 and not parent.stat().st_mode & 0o022,'备份目录不安全。')
    folder(BACKUPS)
    now=timestamp()
    with tempfile.TemporaryDirectory(dir=BACKUPS) as tmp:
        t=Path(tmp)
        for db in ['authentik','remnawave']:
            target=t/(db+'.dump')
            with target.open('wb') as f:
                dc('postgres','exec','-T','postgres','pg_dump','-U','postgres','-Fc',db,output=f,timeout=1800)
            need(target.stat().st_size>0,'空数据库备份。')
        with tarfile.open(t/'settings.tar.gz','w:gz') as archive:
            archive.add(STATE,arcname='server-deploy/state.json')
            for k in DIRS:
                for name in [*render(s,k),'secrets.env','acme.json']:
                    p=project(k)/name
                    if p.is_file() and not p.is_symlink():
                        archive.add(p,arcname=DIRS[k]+'/'+name,recursive=False)
        # 仅对 Komari 数据目录内实际的 SQLite 库使用 SQLite 在线备份。
        for src in (project('komari')/'data').glob('*'):
            if src.is_symlink() or not src.is_file():
                continue
            with src.open('rb') as f:
                if f.read(16)!=b'SQLite format 3\0':
                    continue
            with contextlib.closing(sqlite3.connect(src.as_uri()+'?mode=ro',uri=True)) as a, \
                 contextlib.closing(sqlite3.connect(t/('komari-'+src.name))) as b:
                a.backup(b)
        if not list(t.glob('komari-*')):
            say('提醒：未检测到顶层 SQLite 库，本次仅备份 PostgreSQL 和正式配置。')
        write(t/'.complete',now)
        os.rename(t,BACKUPS/now)
    cutoff=(dt.datetime.now(dt.timezone.utc)-dt.timedelta(days=7)).strftime('%Y%m%dT%H%M%S%fZ')
    for p in BACKUPS.iterdir():
        if (re.fullmatch(r'[0-9]{8}T[0-9]{12}Z',p.name) and p.name<cutoff and not p.is_symlink()
                and p.is_dir() and (p/'.complete').is_file() and (p/'.complete').read_text()==p.name):
            shutil.rmtree(p)
    say('本地备份已完成，含敏感凭据。',BACKUPS/now)

def status(s):
    say('管理机',s['zone'],'阶段',s['stage'],'/ 4')
    for k in DIRS:
        if (project(k)/LIVE).is_file():
            say(k,dc(k,'ps','--format','{{.Service}} {{.State}} {{.Health}}',quiet=True) or '未取得运行信息')
    for role,host in s['hosts'].items():
        if role=='sub':
            say(host,'请用实际订阅链接验证')
            continue
        if role in ('panel','code'):
            say(host,'匿名请求被拦截或重定向' if probe(host,expected=(302,303,307,401,403)) else '需核对认证或连通性')
        else:
            say(host,'HTTPS 可达' if probe(host) else '待核对')
    for name in ['komari-agent.service',SERVICE+'.timer']:
        say(name,run('systemctl','is-active',name,quiet=True) or '未运行或未安装')

def load():
    private(BASE)
    need(not STATE.is_symlink() and STATE.is_file(),'未初始化，请执行 setup。')
    s=json.loads(STATE.read_text())
    need(s['schema']==1 and 0<=s['stage']<=4,'版本或阶段不兼容。')
    return s

def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('action',choices=['check','setup','status','apply','backup'],nargs='?',default='check')
    ap.add_argument('project',choices=DIRS,nargs='?')
    a=ap.parse_args()
    need((a.action=='apply')==bool(a.project),'仅 apply 需要项目名。')
    os.umask(0o077)
    os.environ.update(PATH='/usr/sbin:/usr/bin:/sbin:/bin',HOME='/root')
    for key in list(os.environ):
        if key.startswith(('COMPOSE_','DOCKER_')):
            os.environ.pop(key)
    need(os.geteuid()==0,'请使用 root SSH 终端。')
    if a.action=='check':
        precheck(not STATE.exists())
        return
    if a.action=='status':
        status(load())
        return
    if a.action!='backup':
        need(sys.stdin.isatty() and sys.stdout.isatty(),'请在交互式 SSH 中执行。')
    need(Path(__file__).resolve()==SELF and not SELF.is_symlink() and SELF.stat().st_uid==0 and not SELF.stat().st_mode & 0o022,
         '请使用部署启动器将脚本安装至 /root/server-deploy.py。')
    with open('/run/server-deploy.lock','a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        if a.action=='setup':
            setup()
        elif a.action=='apply':
            apply_draft(load(),a.project)
        else:
            backup(load())

if __name__=='__main__':
    try:
        main()
    except (KeyboardInterrupt,EOFError):
        sys.exit('已中断。已有应用和数据保留。')
    except Problem as err:
        sys.exit('停止 · '+str(err))
    except (ValueError,TypeError,KeyError,IndexError,AttributeError,RecursionError,sqlite3.Error,
            OSError,subprocess.SubprocessError,http.client.HTTPException,getpass.GetPassWarning) as err:
        sys.exit('停止 · '+type(err).__name__+'，请核对当前步骤、目录权限及版本。未输出敏感内容。')
