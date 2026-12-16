#!/usr/bin/env python3
"""One installation's update helper. Run OUTSIDE its container, as its owner.

The registration file is private operator input, never supplied by an agent.
The authenticated instance API supplies only action/plan IDs and policy choices.
"""
import argparse, base64, contextlib, datetime, email.utils, errno, hashlib, io, ipaddress, json, os, platform, re, shutil
import sqlite3, ssl, stat, subprocess, sys, tarfile, tempfile, threading, time, urllib.error, urllib.request, uuid, zipfile
from pathlib import Path

def child_creationflags():
    # Preserve captured protocol streams and existing timeout/job ownership.
    return subprocess.CREATE_NO_WINDOW if sys.platform == 'win32' else 0

REPOSITORIES = {'instance': ('amplifier-constellation-instance','agent-instance','ci.yml'),
                'runtime': ('amplifier-constellation-runtime','agent-runtime','check.yml'),
                'slack': ('amplifier-acp-slack','acp-slack-adapter','check.yml'),
                'teams': ('amplifier-acp-teams','acp-teams-adapter','check.yml')}
CRITICAL = {'stopping','swapping','verifying','rolling_back'}
PARTICIPANT_ACTIONS = ('prepare','verify','restore')
WHEN_IDLE_COMPONENTS_VERSION = 1
LIMIT = 256*1024*1024
PARTICIPANT_RETRIES = 5
FAILURE_RECEIPTS = 25
RETAINED_PLANS = 5
RECOVERY_DELAYS = (5, 15, 45, 120, 300, 900)
MANAGEMENT_PATHS = {'status','updates','updates/report','service-connections','service-connections/report'}
HELPER_FILES = {'worker.py','engine_provider.py','container_provider.py','incus_provider.py',
                'provision-backend.py','container/install.py','container/bridge.py',
                'container/launch-service.py','container/seccomp.json'}

def management_call(registration,action,**data):
    """Owner-fixed transport; requests are JSON, never command arguments."""
    request={'schema':1,'instance_id':registration['instance_id'],'action':action,**data}
    payload=json.dumps(request).encode()
    if len(payload)>2*1024*1024:raise ValueError('management_request_too_large')
    with tempfile.TemporaryFile() as output:
        process=subprocess.run(registration['management']['command'],input=payload,stdout=output,
                               stderr=subprocess.DEVNULL,timeout=60,creationflags=child_creationflags())
        if process.returncode or output.tell()>8*1024*1024:raise ValueError('management_transport_failed')
        output.seek(0);result=json.load(output)
    if not isinstance(result,dict) or set(result)!={'schema','instance_id','result'} or result['schema']!=1 or result['instance_id']!=registration['instance_id'] or not isinstance(result['result'],dict):raise ValueError('invalid_management_response')
    return result['result']

def validate_helper_files(root,files):
    """Validate an export before recording publication intent or changing files."""
    if not isinstance(files,dict) or set(files)!=HELPER_FILES:raise ValueError('invalid_helper_export_inventory')
    decoded={}
    for name,value in files.items():
        content=base64.b64decode(value,validate=True)
        if len(content)>2*1024*1024:raise ValueError('helper_export_too_large')
        if name.endswith('.py'):compile(content,name,'exec')
        decoded[name]=content
        path=root/name
        if path.parent.resolve()!=path.parent or path.is_symlink():raise ValueError('helper_export_symlink')
    return decoded

def publish_helper_files(root,files):
    decoded=validate_helper_files(root,files)
    # The intent is retained until all files are published. After a crash, either
    # worker generation can finish the same export before processing new work.
    for name in sorted(decoded,key=lambda n:n=='worker.py'):
        path=root/name;path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
        if path.parent.resolve()!=path.parent or path.is_symlink():raise ValueError('helper_export_symlink')
        temporary=None
        try:
            with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as out:
                temporary=Path(out.name)
                out.write(decoded[name]);out.flush();os.fsync(out.fileno())
            temporary.chmod(0o700 if name=='worker.py' else 0o600);os.replace(temporary,path)
        finally:
            if temporary is not None:temporary.unlink(missing_ok=True)

class LockBusy(BlockingIOError):
    """The existing owner still holds a local installation lock."""

class EnrollmentYield(RuntimeError):
    """An idle helper is yielding to its installation's enrollment operation."""

def enrollment_idle(state,root):
    if state.get('transaction') or state.get('active_request') or state.get('helper_refresh') or state.get('state') in CRITICAL|{'waiting_for_idle','recovery_required'}:
        return False
    root=Path(root)
    if (root/'connection-operation.json').exists():return False
    outbox=root/'connection-report.json'
    if outbox.exists():
        # A terminal report awaiting delivery is retained, not new work. An
        # unknown/unsettled report is still part of the original operation.
        value=read(outbox)
        if any(row.get('settled') is not True for row in value.get('connections',[])):return False
        if value.get('add_result') and value['add_result'].get('settled') is not True:return False
    return True

def read(path): return json.loads(Path(path).read_text())
def write(path,value):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    temporary=None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent,mode='w',delete=False,encoding='utf-8') as f:
            temporary=Path(f.name)
            json.dump(value,f,indent=2);f.flush();os.fsync(f.fileno())
        temporary.chmod(0o600);os.replace(temporary,path)
    finally:
        if temporary is not None:temporary.unlink(missing_ok=True)

def prune_receipts(folder,limit=FAILURE_RECEIPTS):
    """Only ordinary receipt files in this helper-owned directory; never links."""
    folder=Path(folder)
    if not folder.is_dir() or folder.is_symlink():return
    files=[p for p in folder.iterdir() if stat.S_ISREG(p.lstat().st_mode)]
    for path in sorted(files,key=lambda p:(p.stat().st_mtime_ns,p.name),reverse=True)[limit:]:
        path.unlink(missing_ok=True)

def prune_stale_temps(root,now=None):
    """Recover crash-left atomic-write files, not arbitrary temporary folders."""
    cutoff=(time.time() if now is None else now)-86400
    for directory,folders,files in os.walk(root,followlinks=False):
        # This is private updater state, not an installed engine or agent home.
        folders[:]=[name for name in folders if not (Path(directory)/name).is_symlink()]
        for name in files:
            if not re.fullmatch(r'tmp[a-z0-9_]{8}',name):continue
            path=Path(directory)/name;info=path.lstat()
            if stat.S_ISREG(info.st_mode) and info.st_mtime<cutoff:path.unlink(missing_ok=True)

class CommandFailed(RuntimeError):
    def __init__(self,returncode,stderr):
        super().__init__('command_failed')
        self.returncode=returncode
        # Arbitrary provider stderr can include credentials, argv and private
        # context. Publish only a known exception label, never its prose.
        labels=('ContinuityError','Refused','ValueError','RuntimeError','OSError',
                'PermissionError','FileNotFoundError','TimeoutError')
        tail=stderr[-8192:].decode(errors='replace') if isinstance(stderr,bytes) else str(stderr or '')[-8192:]
        label=next((name for name in labels if re.search(r'\b'+name+r'\b',tail)),None)
        self.stderr_summary=(label+': ' if label else '')+'[provider details withheld]'

class ComponentChecksFailed(RuntimeError):
    pass

class ParticipantIntegrityError(ValueError):
    """Context tampering is never a degradable participant outage."""

def check_error(error,stage):
    result={'stage':stage,'type':type(error).__name__}
    if isinstance(error,CommandFailed):
        result.update(code='command_failed',returncode=error.returncode,stderr=error.stderr_summary)
    elif isinstance(error,subprocess.TimeoutExpired):result['code']='command_timeout'
    elif isinstance(error,GitHubRateLimited):result.update(code='github_rate_limited',retry_at_ms=error.retry_at_ms)
    return result
def digest(path):
    result=hashlib.sha256()
    with Path(path).open('rb') as f:
        while block:=f.read(1024*1024):result.update(block)
    return result.hexdigest()
def run(argv,timeout=90,env=None):
    p=subprocess.run([str(a) for a in argv],capture_output=True,stdin=subprocess.DEVNULL,timeout=timeout,env=env,creationflags=child_creationflags())
    if p.returncode: raise CommandFailed(p.returncode,p.stderr)
    return p.stdout

def stop_launchd(service,timeout=90):
    # bootout acknowledges removal before the old process and launchd job have
    # necessarily exited. Wait for absence before replacing or bootstrapping.
    # Only status reads repeat; the accepted stop is dispatched once.
    deadline=time.monotonic()+timeout
    def status():
        remaining=deadline-time.monotonic()
        if remaining<=0:raise TimeoutError('launchd_stop_did_not_settle')
        result=subprocess.run(['launchctl','print',service],capture_output=True,timeout=min(5,remaining),creationflags=child_creationflags())
        if result.returncode not in (0,113):raise RuntimeError('launchd_service_state_unknown')
        if time.monotonic()>=deadline:raise TimeoutError('launchd_stop_did_not_settle')
        return result.returncode
    if status()==113:return
    run(['launchctl','bootout',service],timeout=max(.001,deadline-time.monotonic()))
    while status()!=113:
        time.sleep(min(.05,max(0,deadline-time.monotonic())))

def version(text):
    m=re.search(r'\bv?(\d+)\.(\d+)\.(\d+)',text)
    if not m: raise ValueError('version_unavailable')
    return tuple(map(int,m.groups()))

def local_api_base(config):
    # Connect to the enrolled listener, not a public URL or guessed loopback.
    # Match Instance's local address selection for wildcard and IPv6 binds.
    server=config['server'];address=ipaddress.ip_address(server.get('bind','127.0.0.1'))
    if address.is_unspecified:address=ipaddress.ip_address('::1' if address.version==6 else '127.0.0.1')
    host='['+str(address)+']' if address.version==6 else str(address)
    return 'https://'+host+':'+str(int(server['port']))+'/api/v1/'

def validate_service_connections(catalog):
    if catalog is None:return
    if catalog.get('schema')!=1 or set(catalog)-{'schema','services','connections'}:raise ValueError('invalid_connection_catalog')
    services=catalog.get('services',[]);connections=catalog.get('connections',[])
    if len(services)>32 or len(connections)>64:raise ValueError('connection_catalog_too_large')
    ids=set();providers=set();names=set()
    for service in services:
        if set(service)-{'id','label','setup_url','add','add_commands'} or not re.fullmatch('[a-zA-Z0-9_.:-]{1,128}',service['id']) or service['id'] in names:raise ValueError('invalid_connection_service')
        names.add(service['id'])
        if service.get('add'):
            a=service['add']
            if set(a)!={'revision','fields'} or not isinstance(a['revision'],str) or not 1<=len(a['revision'])<=128 or not isinstance(a['fields'],list) or len(a['fields'])>16:raise ValueError('invalid_add_template')
            if set(service.get('add_commands',{}))!={'add','status'}:raise ValueError('fixed_add_commands_required')
            for argv in service['add_commands'].values():
                if not isinstance(argv,list) or not argv or not all(isinstance(v,str) and '\x00' not in v for v in argv) or not Path(argv[0]).is_absolute():raise ValueError('fixed_absolute_add_commands_required')
        if not service.get('setup_url'):continue
        url=urllib.parse.urlparse(service['setup_url'])
        try:loopback=ipaddress.ip_address(url.hostname).is_loopback
        except ValueError:loopback=False
        if not url.hostname or url.username or url.password or url.fragment or not (url.scheme=='https' or url.scheme=='http' and loopback):raise ValueError('invalid_connection_setup_url')
    for connection in connections:
        if not {'id','service','label','revision','context_provider_ids','commands'}<=set(connection) or set(connection)-{'id','service','label','revision','context_provider_ids','commands','settings_url'} or connection['service'] not in names or not re.fullmatch('[a-zA-Z0-9_.:-]{1,128}',connection['id']) or connection['id'] in ids:raise ValueError('invalid_saved_connection')
        ids.add(connection['id'])
        if connection.get('settings_url'):
            url=urllib.parse.urlparse(connection['settings_url'])
            try:loopback=ipaddress.ip_address(url.hostname).is_loopback
            except ValueError:loopback=False
            if not url.hostname or url.username or url.password or url.fragment or not (url.scheme=='https' or url.scheme=='http' and loopback):raise ValueError('invalid_connection_settings_url')
        if not isinstance(connection['revision'],str) or not 1<=len(connection['revision'])<=128:raise ValueError('invalid_connection_revision')
        if len(connection['context_provider_ids'])>16:raise ValueError('invalid_context_bindings')
        for provider in connection['context_provider_ids']:
            if not re.fullmatch('[a-zA-Z0-9_.:-]{1,128}',provider) or provider in providers:raise ValueError('overlapping_context_bindings')
            providers.add(provider)
        if set(connection['commands'])!={'status','connect','disconnect'}:raise ValueError('fixed_connection_commands_required')
        for argv in connection['commands'].values():
            if not isinstance(argv,list) or not argv or not all(isinstance(a,str) and '\x00' not in a for a in argv) or not Path(argv[0]).is_absolute():raise ValueError('fixed_absolute_connection_commands_required')
    for entry in services+connections:
        if not isinstance(entry['label'],str) or not 1<=len(entry['label'].strip())<=200:raise ValueError('invalid_connection_label')

def connection_call(entry,action,request_id):
    payload={'schema':1,'connection_id':entry['id'],'revision':entry['revision'],'action':action,'request_id':request_id}
    # Host-owned executable only; stdin is data, never shell or interpolated argv.
    with tempfile.TemporaryFile() as output:
        process=subprocess.run(entry['commands'][action],input=json.dumps(payload).encode(),stdout=output,stderr=subprocess.DEVNULL,timeout=30,creationflags=child_creationflags())
        if process.returncode or output.tell()>65536:raise ValueError('connection_command_failed')
        output.seek(0);result=json.load(output)
    if set(result)-{'schema','connection_id','state','request_id','settled','message','context_ready','context_quiesced','failed'} or result.get('schema')!=1 or result.get('connection_id')!=entry['id'] or result.get('state') not in ['connected','disconnected','busy','unknown'] or result.get('request_id')!=request_id or not isinstance(result.get('settled'),bool) or not isinstance(result.get('message',''),str) or len(result.get('message',''))>1000:raise ValueError('invalid_connection_result')
    if not isinstance(result.get('context_ready',False),bool) or not isinstance(result.get('context_quiesced',False),bool) or not isinstance(result.get('failed',False),bool):raise ValueError('invalid_connection_result')
    result.setdefault('message','');result.setdefault('context_ready',False);result.setdefault('context_quiesced',False);result.setdefault('failed',False)
    return result

def load_registration(path):
    c=read(path)
    validate_service_connections(c.get('service_connections'))
    if c.get('schema')!=1 or not c.get('components') or len(c['components'])>16: raise ValueError('invalid_registration')
    for key in ['home','state']:
        if not Path(c[key]).is_absolute(): raise ValueError('absolute_paths_required')
    # The helper state and any host credentials must not be in an agent's mounted home.
    if Path(c['state']).resolve().is_relative_to(Path(c['home']).resolve()): raise ValueError('helper_state_must_be_outside_agent_home')
    if 'management' in c:
        transport=c['management'];argv=transport.get('command') if isinstance(transport,dict) else None
        if not isinstance(transport,dict) or set(transport)!={'protocol','command'} or transport['protocol']!=1 or not isinstance(argv,list) or not argv or not all(isinstance(v,str) and '\x00' not in v for v in argv) or not Path(argv[0]).is_absolute():raise ValueError('fixed_management_transport_required')
        if c.get('slack_homes') or any(p.get('provider','github')!='command' for p in c['components']):raise ValueError('remote_components_require_owner_providers')
    ids=set()
    for p in c['components']:
        if p['id'] in ids or not re.fullmatch('[a-z][a-z0-9-]{0,63}',p['id']):raise ValueError('invalid_component_id')
        ids.add(p['id'])
        if p.get('provider','github')=='github':
            if p['kind'] not in REPOSITORIES: raise ValueError('unsupported_component')
            if not Path(p['binary']).is_file() or Path(p['binary']).is_symlink():raise ValueError('ordinary_binary_required')
        elif p['provider']=='command':
            # Extensible owner-enrolled provider. No values from chat enter argv.
            if p.get('protocol',1) not in (1,2):raise ValueError('unsupported_command_protocol')
            actions=['status','plan','apply','rollback']+(['verify'] if p.get('protocol')==2 else [])
            for action in actions:
                a=p['commands'][action]
                if not a or not Path(a[0]).is_absolute() or not all(isinstance(x,str) for x in a):raise ValueError('fixed_absolute_provider_commands_required')
        else: raise ValueError('unsupported_provider')
    if 'when_idle_components' in c:
        selected = c['when_idle_components']
        if (not isinstance(selected, list) or not selected
                or not all(isinstance(name, str) and name in ids for name in selected)
                or len(set(selected)) != len(selected)):
            raise ValueError('invalid_when_idle_components')
    service_names=set()
    for s in c.get('services',[]):
        if s['kind'] not in ['systemd-user','launchd','scheduled-task']:raise ValueError('unsupported_service')
        if not re.fullmatch(r'[A-Za-z0-9_.@-]+',s['name']):raise ValueError('invalid_service_name')
        if s['name'] in service_names:raise ValueError('duplicate_service_name')
        service_names.add(s['name'])
    for p in c['components']:
        if 'service_name' in p and p['service_name'] not in service_names:raise ValueError('unknown_component_service')
    for p in c['components']:
        if 'restart_scope' in p:
            scope=p['restart_scope']
            if not isinstance(scope.get('instance'),bool) or not set(scope.get('services',[]))<=service_names or not set(scope.get('slack_homes',[]))<=set(c.get('slack_homes',[])):raise ValueError('invalid_component_restart_scope')
    seen=set()
    for p in c.get('participants',[]):
        if p.get('protocol')!=1 or not re.fullmatch('[a-z][a-z0-9-]{0,63}',p.get('id','')) or p['id'] in seen:raise ValueError('invalid_participant')
        seen.add(p['id'])
        if not p.get('components') or not all(isinstance(i,str) for i in p['components']):raise ValueError('invalid_participant_scope')
        for action in PARTICIPANT_ACTIONS:
            argv=p['commands'][action]
            if not argv or not all(isinstance(v,str) for v in argv) or not Path(argv[0]).is_absolute():raise ValueError('fixed_absolute_participant_commands_required')
    return c

def http_json(url,body=None,headers=None,ctx=None,method=None):
    r=urllib.request.Request(url,data=None if body is None else json.dumps(body).encode(),headers={'Content-Type':'application/json',**(headers or {})},method=method)
    with urllib.request.urlopen(r,context=ctx,timeout=15) as f:return json.loads(f.read(2*1024*1024))

class GitHubRateLimited(RuntimeError):
    def __init__(self,retry_at_ms):
        self.retry_at_ms=int(retry_at_ms)
        when=datetime.datetime.fromtimestamp(self.retry_at_ms/1000,datetime.timezone.utc).isoformat()
        super().__init__('GitHub API quota exhausted; retry after '+when)

def github_rate_limit(status,headers,body=b''):
    headers={k.lower():v for k,v in headers.items()}
    message=body.decode(errors='replace').lower() if isinstance(body,bytes) else str(body).lower()
    if status not in (403,429) or not (status==429 or headers.get('x-ratelimit-remaining')=='0'
            or 'retry-after' in headers or 'rate limit' in message):return None
    now=time.time();deadlines=[now+60]
    if headers.get('x-ratelimit-remaining')=='0':
        try:deadlines.append(float(headers['x-ratelimit-reset']))
        except (KeyError,ValueError):pass
    if 'retry-after' in headers:
        try:deadlines.append(now+float(headers['retry-after']))
        except ValueError:
            try:deadlines.append(email.utils.parsedate_to_datetime(headers['retry-after']).timestamp())
            except (ValueError,TypeError,OverflowError):pass
    finite=[v for v in deadlines if now<=v<253402300800]
    return GitHubRateLimited(int(max(finite)*1000))

def owner_github_available():
    # This is a local credential-store query, not an API request. Never copy the
    # token into state, arguments, the agent environment or diagnostics.
    try:
        p=subprocess.run(['gh','auth','token','--hostname','github.com'],capture_output=True,
                         stdin=subprocess.DEVNULL,timeout=10,creationflags=child_creationflags())
        return p.returncode==0 and bool(p.stdout.strip())
    except (OSError,subprocess.TimeoutExpired):return False

def github_cli_json(path):
    p=subprocess.run(['gh','api','--include','--hostname','github.com',path],capture_output=True,
                     stdin=subprocess.DEVNULL,timeout=90,creationflags=child_creationflags())
    # gh owns authentication and HTTP. Its included response headers retain the
    # actual account's retry deadline; do not reuse an anonymous quota deadline.
    head,separator,body=p.stdout.replace(b'\r\n',b'\n').partition(b'\n\n')
    lines=head.decode(errors='replace').splitlines()
    match=re.fullmatch(r'HTTP/\S+ (\d{3})(?: .*)?',lines[0]) if lines else None
    if not separator or not match:raise RuntimeError('GitHub CLI metadata response unavailable; check the owner GitHub login')
    status=int(match[1]);headers=dict(line.split(':',1) for line in lines[1:] if ':' in line)
    headers={k:v.strip() for k,v in headers.items()}
    limited=github_rate_limit(status,headers,body)
    if limited:raise limited
    if status==401:raise RuntimeError('Owner GitHub login is invalid; sign in again on this host')
    if p.returncode or not 200<=status<300:raise RuntimeError('GitHub metadata request failed (HTTP '+str(status)+')')
    return json.loads(body)

_github_local=threading.local()

@contextlib.contextmanager
def github_metadata_session():
    previous=getattr(_github_local,'session',None)
    _github_local.session={'responses':{},'authenticated':None}
    try:yield
    finally:_github_local.session=previous

def gh(path):
    # One coherent metadata view per plan. Runtime aliases and multiple Slack
    # connectors must not spend a new public request for each identical lookup.
    session=getattr(_github_local,'session',None)
    if session is not None and path in session['responses']:return session['responses'][path]
    authenticated=session['authenticated'] if session is not None else None
    if authenticated is None:
        authenticated=owner_github_available()
        if session is not None:session['authenticated']=authenticated
    if authenticated:
        value=github_cli_json(path)
    else:
        try:value=http_json('https://api.github.com/'+path,headers={'User-Agent':'Constellation-installation-updates'})
        except urllib.error.HTTPError as error:
            limited=github_rate_limit(error.code,error.headers,error.read(8192))
            if limited:raise limited from None
            raise RuntimeError('GitHub metadata request failed (HTTP '+str(error.code)+')') from None
    if session is not None:session['responses'][path]=value
    return value

def download(url,destination,expected):
    if not url.startswith('https://github.com/microsoft/') or not re.fullmatch('sha256:[0-9a-f]{64}',expected):raise ValueError('unverified_release_asset')
    with urllib.request.urlopen(url,timeout=90) as f,Path(destination).open('wb') as out:
        total=0
        while block:=f.read(1024*1024):
            total+=len(block)
            if total>LIMIT:raise ValueError('asset_too_large')
            out.write(block)
    if 'sha256:'+digest(destination)!=expected:raise ValueError('asset_digest_mismatch')

def extract(data,binary_name,limit=LIMIT):
    """Select only an ordinary exact-name binary, never extract arbitrary paths."""
    if data[:2]==b'PK':
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            entries=[i for i in z.infolist() if i.filename==binary_name and not i.is_dir() and (i.external_attr>>16)&0o170000!=0o120000]
            if len(entries)==1 and entries[0].file_size<=limit:return z.read(entries[0])
            archives=[i for i in z.infolist() if '/' not in i.filename and i.filename.endswith('.tar.gz')]
            if len(archives)==1 and archives[0].file_size<=limit:return extract(z.read(archives[0]),binary_name,limit)
    else:
        with tarfile.open(fileobj=io.BytesIO(data),mode='r:*') as t:
            entries=[i for i in t.getmembers() if i.name in (binary_name,'./'+binary_name) and i.isfile() and i.size<=limit]
            if len(entries)==1:return t.extractfile(entries[0]).read()
    raise ValueError('unsupported_archive_layout')

def platform_names():
    osname=platform.system();arch={'arm64':'aarch64','aarch64':'aarch64','amd64':'x86_64','x86_64':'x86_64'}[platform.machine().lower()]
    return osname,arch,{'Linux':arch+'-unknown-linux-gnu','Darwin':arch+'-apple-darwin','Windows':arch+'-pc-windows-msvc'}[osname]

def candidate(component,channel,folder,*,observed=None,inspect_candidate=None):
    kind=component['kind'];repo,binary,workflow=REPOSITORIES[kind];repo='microsoft/'+repo
    osname,arch,target=platform_names() if observed is None else observed['platform'];binary+=('.exe' if osname=='Windows' else '')
    current=run([component['binary'],'--version']).decode().strip() if observed is None else observed['version']
    installed=digest(component['binary']) if observed is None else observed['sha256']
    if observed is not None and (inspect_candidate is None or not re.fullmatch('[0-9a-f]{64}',installed)):raise ValueError('remote_candidate_inspection_required')
    if channel=='stable':
        release=gh('repos/'+repo+'/releases/latest');tag=release['tag_name']
        if version(tag)<=version(current):return {'id':component['id'],'version':current,'installed_sha256':installed,'available':False,'reason':'installed_version_is_current_or_newer'}
        names=[binary.removesuffix('.exe')+'-'+target+'.tar.gz',binary.removesuffix('.exe')+'-'+tag.lstrip('v')+'-'+target+'.tar.gz',binary.removesuffix('.exe')+'-'+tag.lstrip('v')+'-'+{'Linux':'linux','Darwin':'macos','Windows':'windows'}[osname]+'-'+arch+('.zip' if osname=='Windows' else '.tar.gz')]
        asset=next((a for a in release['assets'] if a['name'] in names),None)
        if not asset:raise ValueError('release_not_available_for_platform')
        archive=folder/(component['id']+'.archive');download(asset['browser_download_url'],archive,asset.get('digest',''))
        source={'repository':repo,'tag':tag,'asset_digest':asset['digest'],'url':release['html_url']}
    else:
        runs=gh('repos/'+repo+'/actions/workflows/'+workflow+'/runs?branch=main&event=push&status=success&per_page=20')['workflow_runs']
        build=next((r for r in runs if r['conclusion']=='success' and r['event']=='push' and r['head_branch']=='main' and r['repository']['full_name']==repo),None)
        if not build:raise ValueError('no_passing_main_build')
        prefix='candidate' if kind=='instance' else binary.removesuffix('.exe')
        name=prefix+'-'+{'Linux':'Linux','Darwin':'macOS','Windows':'Windows'}[osname]+'-'+('ARM64' if arch=='aarch64' else 'X64')+'-'+build['head_sha']
        assets=gh('repos/'+repo+'/actions/runs/'+str(build['id'])+'/artifacts?per_page=100')['artifacts']
        a=next((a for a in assets if a['name']==name and not a['expired']),None)
        if not a or a['size_in_bytes']>LIMIT or not re.fullmatch('sha256:[0-9a-f]{64}',a.get('digest','')):raise ValueError('verified_build_unavailable')
        archive=folder/(component['id']+'.archive')
        # gh needs the installation owner's account for Actions artifacts; it is
        # never injected into the agent. Bound disk use and time during streaming.
        with archive.open('wb') as out:
            proc=subprocess.Popen(['gh','api','--hostname','github.com','repos/'+repo+'/actions/artifacts/'+str(a['id'])+'/zip'],stdout=out,stderr=subprocess.DEVNULL,stdin=subprocess.DEVNULL,creationflags=child_creationflags())
            try:
                end=time.monotonic()+120
                while proc.poll() is None:
                    if time.monotonic()>end or archive.stat().st_size>LIMIT:raise ValueError('artifact_download_limit')
                    time.sleep(.1)
                if proc.returncode:raise ValueError('development_channel_requires_github_artifact_access')
            finally:
                if proc.poll() is None:proc.kill()
                proc.wait()
        if 'sha256:'+digest(archive)!=a['digest']:raise ValueError('artifact_digest_mismatch')
        source={'repository':repo,'commit':build['head_sha'],'run_id':build['id'],'url':build['html_url'],'asset_digest':a['digest']}
    target_file=folder/(component['id']+'.candidate');target_file.write_bytes(extract(archive.read_bytes(),binary));target_file.chmod(0o700);archive.unlink()
    new_version=run([target_file,'--version']).decode().strip() if inspect_candidate is None else inspect_candidate(target_file)
    if not new_version.startswith(binary.removesuffix('.exe')+' ') or version(new_version)<version(current):raise ValueError('candidate_identity_or_version_mismatch')
    return {'id':component['id'],'version':current,'target_version':new_version,'installed_sha256':installed,'sha256':digest(target_file),'available':digest(target_file)!=installed,**source}

class Worker:
    def __init__(self,registration,*,locked_root=None):
        self.registration=Path(registration)
        self.c=load_registration(registration);self.home=Path(self.c['home']);self.root=Path(self.c['state'])
        if locked_root is not None and self.root.resolve()!=Path(locked_root).resolve():raise ValueError('helper_state_changed_before_lock')
        self.root.mkdir(parents=True,exist_ok=True,mode=0o700)
        self.file=self.root/'state.json';self.state=read(self.file) if self.file.exists() else {'state':'idle','components':[],'last_check':0}
        self.context=None if self.c.get('management') else ssl.create_default_context(cafile=str(self.home/'tls/root-ca.crt'))
        self._reporting_threads=[]
        if self.state.get('helper_refresh'):self.finish_helper_refresh()
    def api(self,path='updates',body=None):
        if self.c.get('management'):
            if path not in MANAGEMENT_PATHS or (body is not None)!=path.endswith('/report'):raise ValueError('unsupported_update_management_request')
            result=management_call(self.c,'api',path=path,body=body)
            if path=='status' and result.get('instance_id')!=self.c['instance_id']:raise ValueError('instance_identity_mismatch')
            return result
        config=read(self.home/'config.json')['config'];token=(self.home/'secrets/control-token').read_text().strip()
        return http_json(local_api_base(config)+path,body,{'Authorization':'Bearer '+token},self.context)
    def save(self,**values):self.state.update(values,updated_at=int(time.time()*1000));write(self.file,self.state)
    def report(self,drain=False,finished=None):
        public=dict(self.state)
        if 'when_idle_components' in self.c:
            public['when_idle_components'] = self.c['when_idle_components']
        if public.get('helper_refresh'):
            public['helper_refresh']={'pending':True,'binary_sha256':public['helper_refresh']['binary_sha256']}
        tx=public.get('transaction')
        if tx:
            public['transaction']={k:tx.get(k) for k in ('id','plan_id','phase','outcome','attempted','restored','released_degraded','recovery_failures','next_retry_at_ms')}
            public['transaction']['participants']=[p['id'] for p in tx['participants']]
        return self.api('updates/report',{'status':public,'finished_request':finished,'drain_seconds':60 if drain else 0})
    def full_restart_scope(self):
        return {'services':[s['name'] for s in self.c.get('services',[])],
                'instance':True,'slack_homes':self.c.get('slack_homes',[])}
    def restart_scope(self,plan):
        """Keep a connector-only update out of unrelated ACP connections.

        Recognize older registrations by the connector's installed identity.
        Unknown providers and runtime/instance changes retain full dependencies.
        """
        names=set();homes=[];instance=False
        registered={s['name'] for s in self.c.get('services',[])}
        by_id={p['id']:p for p in self.c['components']}
        for part in plan['components']:
            if not part['available']:continue
            p=by_id[part['id']]
            if 'restart_scope' in p:
                scope=p['restart_scope'];names.update(scope['services']);homes.extend(scope['slack_homes']);instance=instance or scope['instance'];continue
            if p.get('provider','github')!='github' or p.get('kind')!='slack':return self.full_restart_scope()
            home=Path(p['binary']).parent.parent
            if str(home) not in self.c.get('slack_homes',[]):return self.full_restart_scope()
            name=p.get('service_name')
            if name is None:
                try:
                    identity=str(uuid.UUID(read(home/'adapter.json')['id']))
                    name='acp-slack-adapter-'+identity+'.service'
                    if name not in registered:name=read(home/'install.json')['service']['name']
                except (OSError,ValueError,KeyError,TypeError):return self.full_restart_scope()
            if name not in registered:return self.full_restart_scope()
            names.add(name);homes.append(str(home))
        return {'services':[s['name'] for s in self.c.get('services',[]) if s['name'] in names],
                'instance':instance,'slack_homes':list(dict.fromkeys(homes))}
    def service_snapshot(self,scope):
        result={}
        for service in self.c.get('services',[]):
            if service['name'] not in scope['services']:continue
            if service['kind']=='systemd-user':
                state=run(['systemctl','--user','show',service['name'],'--property=ActiveState','--value']).decode().strip()
                if state not in ('active','inactive','failed'):raise ValueError('service_transition_in_progress')
                result[service['name']]=state=='active'
            elif service['kind']=='launchd':
                result[service['name']]=subprocess.run(['launchctl','print',service['domain']+'/'+service['name']],capture_output=True,creationflags=child_creationflags()).returncode==0
            else:
                value=run(['powershell.exe','-NoProfile','-NonInteractive','-Command',"(Get-ScheduledTask -TaskName '"+service['name']+"').State"]).decode().strip()
                result[service['name']]=value=='Running'
        return result
    def control(self,action,scope=None):
        scope=scope or self.full_restart_scope()
        services=[s for s in self.c.get('services',[]) if s['name'] in scope['services']]
        snapshot=self.state.get('service_snapshot',{})
        for s in (reversed(services) if action=='stop' else services):
            if s['name'] in snapshot and not snapshot[s['name']]:continue
            if s['kind']=='systemd-user':run(['systemctl','--user',action,s['name']])
            elif s['kind']=='launchd':
                if action=='stop':
                    stop_launchd(s['domain']+'/'+s['name'])
                else:run(['launchctl','bootstrap',s['domain'],s['file']])
            else:
                verb='Start' if action=='start' else 'Stop'
                run(['powershell.exe','-NoProfile','-NonInteractive','-Command',verb+'-ScheduledTask -TaskName "'+s['name']+'"'])
    def health(self,expected,scope=None):
        scope=scope or self.full_restart_scope()
        deadline=time.monotonic()+60
        while time.monotonic()<deadline:
            try:
                status=self.api('status')
                if status['instance_id']!=self.c['instance_id']:raise ValueError('instance_identity_mismatch')
                # A remote provider verifies its actual running executable and
                # service generation. A pre-effect refusal may preserve the
                # original process; do not force a restart just to reset uptime.
                if scope['instance'] and not self.c.get('management') and status['uptime_ms']>90000:raise ValueError('instance_not_restarted')
                for p in self.c['components']:
                    if p.get('provider','github')=='github' and digest(p['binary'])!=expected[p['id']]:raise ValueError('installed_binary_mismatch')
                for home in scope['slack_homes']:
                    component=next((p for p in self.c['components'] if p.get('kind')=='slack' and str(Path(p['binary']).parent.parent)==home),{})
                    if self.state.get('service_snapshot',{}).get(component.get('service_name')) is False:continue
                    cfg=read(Path(home)/'adapter.json');ctx=ssl.create_default_context(cafile=str(Path(home)/'tls/root-ca.crt'))
                    h={'Authorization':'Bearer '+(Path(home)/'secrets/control-token').read_text().strip()}
                    value=http_json(local_api_base(cfg)+'status',headers=h,ctx=ctx)
                    if cfg['enabled'] and value.get('state',{}).get('slack_connection',{}).get('state')!='connected':raise ValueError('slack_reconnecting')
                    if cfg['enabled'] and value.get('runtime',{}).get('updated_at',0)<self.state.get('cutover_at',0):raise ValueError('old_slack_process')
                return
            except Exception:time.sleep(.5)
        raise ValueError('reconnection_verification_failed')
    def provider_call(self,component,action,folder):
        env=os.environ.copy()
        if component.get('protocol')==2:
            env['CONSTELLATION_UPDATE_PLAN']=str(folder/(component['id']+'.provider.json'))
        tx=self.state.get('transaction')
        if tx:env['CONSTELLATION_UPDATE_TRANSACTION']=tx['id']
        return run(component['commands'][action],timeout=600,env=env)
    def provider_verify(self,plan):
        folder=self.root/'plans'/plan['id']
        for p in self.c['components']:
            if p.get('provider')=='command' and p.get('protocol')==2 and p['id'] in plan.get('provider_attempts',[]):
                self.provider_call(p,'verify',folder)
    @contextlib.contextmanager
    def reporting(self):
        stopped=threading.Event()
        def heartbeat():
            while not stopped.wait(15):
                try:self.report(drain=getattr(self,'_drain_active',False))
                except Exception:pass  # An intentional Instance restart is expected.
        thread=threading.Thread(target=heartbeat,daemon=True)
        self._reporting_threads=[t for t in getattr(self,'_reporting_threads',[]) if t.is_alive()]+[thread]
        thread.start()
        try:yield
        finally:stopped.set();thread.join(timeout=16)

    def enrollment_ready(self):
        # A timed heartbeat join can leave an already-dispatched report in
        # flight. Keep this helper's lifetime ownership until it settles; the
        # installer remains bounded and may refuse instead of restarting it.
        return enrollment_idle(self.state,self.root) and not any(t.is_alive() for t in getattr(self,'_reporting_threads',[]))
    def plan(self,policy,*,when_idle_components=None):
        if self.state.get('github_retry_at_ms',0)>int(time.time()*1000):
            raise GitHubRateLimited(self.state['github_retry_at_ms'])
        if self.state.get('github_retry_at_ms'):self.save(github_retry_at_ms=0)
        with self.reporting(),github_metadata_session():
            if when_idle_components is not None and when_idle_components != self.when_idle_components(policy):
                raise ValueError('when_idle_components_changed')
            discovery = self.build_plan(policy)
            if when_idle_components is None or not any(part['available'] and part['id'] in when_idle_components
                                                       for part in discovery['components']):
                return discovery
            return self.build_plan(policy, discovery=discovery)
    def defer_github_check(self,error,now):
        if self.state.get('github_retry_at_ms',0)>now:
            self.save(state='check_failed',error=str(GitHubRateLimited(self.state['github_retry_at_ms'])))
            return
        count=min(self.state.get('github_rate_limit_count',0)+1,7)
        retry=max(error.retry_at_ms,now+min(60*2**(count-1),3600)*1000)
        self.save(state='check_failed',last_check=now,github_retry_at_ms=retry,
                  github_rate_limit_count=count,error=str(GitHubRateLimited(retry)))
    def when_idle_components(self, policy):
        if policy['install'] == 'on_request' and policy['check_minutes']:
            return self.c.get('when_idle_components')
        return None

    def build_plan(self,policy,*,discovery=None):
        identifier=str(uuid.uuid4());folder=self.root/'plans'/identifier;folder.mkdir(parents=True,mode=0o700)
        self.save(state='checking',error=None);self.report();components=[]
        offers = {part['id']:part for part in discovery['components']} if discovery else {}
        when_idle_components = self.when_idle_components(policy) if discovery else None
        failures=[]
        for p in self.c['components']:
            stage='candidate'
            try:
                if discovery and p['id'] not in when_idle_components:
                    offer = offers[p['id']]
                    part = dict(offer, available=False, available_at_check=offer['available'],
                                reason='outside_idle_selection')
                    result = {'available':False, 'version':offer.get('version',''), 'reason':'outside_idle_selection'}
                elif p.get('provider','github')=='github':
                    part = candidate(p,policy['channel'],folder)
                else:
                    stage='status';current=json.loads(run(p['commands']['status']).decode())
                    stage='plan';result=json.loads(self.provider_call(p,'plan',folder).decode())
                    if not isinstance(result.get('available'),bool):raise ValueError('invalid_provider_availability')
                    part={'id':p['id'],'available':result['available'],'version':str(current.get('version','')),'target_version':str(result.get('version','')),'provider':'command'}
                if p.get('provider')=='command' and p.get('protocol')==2 and not part.get('check_error'):
                    stage='freeze_plan';file=folder/(p['id']+'.provider.json')
                    write(file,{'id':identifier,'component':p['id'],'plan':result})
                    part['provider_plan_sha256']=digest(file)
            except Exception as error:
                failures.append(error)
                previous=next((x for x in self.state.get('components',[]) if x['id']==p['id']),{})
                part={'id':p['id'],'version':previous.get('version',''),'available':False,
                      'check_error':check_error(error,stage)}
                if p.get('provider')=='command':part['provider']='command'
                else:
                    # Keep independent verification of unchanged local binaries.
                    # If even this fails, apply still refuses rather than making
                    # an unverified backup of a broken installation.
                    try:part['installed_sha256']=digest(p['binary'])
                    except OSError:pass
            if discovery and p['id'] in when_idle_components:
                # Command providers own their opaque staging paths and receipts for each
                # plan ID. Compare the public offer before sealing the new execution.
                expected = dict(offers[p['id']])
                expected.pop('provider_plan_sha256', None)
                actual=dict(part);actual.pop('provider_plan_sha256',None)
                if not part.get('check_error') and (actual != expected or (part['available'] and not part.get('target_version'))):
                    raise ValueError('scheduled_component_offer_changed')
            components.append(part)
        plan={'id':identifier,'components':components,'policy_revision':policy['revision'],'channel':policy['channel'],'created_at':int(time.time()*1000)}
        if discovery:
            plan['when_idle_components'] = list(when_idle_components)
            plan['discovery_plan_id'] = discovery['id']
            plan['discovery_plan_sha256'] = digest(self.root/'plans'/discovery['id']/'plan.json')
        plan['restart_scope']=self.restart_scope(plan)
        plan['participants']=self.selected_participants(plan)
        plan['registration_sha256']=self.registration_digest()
        write(folder/'plan.json',plan)
        provenance = {}
        if 'when_idle_components' in self.c:
            provenance['discovery_plan_id'] = discovery['id'] if discovery else identifier
        checked=sum(not p.get('check_error') for p in components)
        state='available' if any(p['available'] for p in components) else 'degraded' if checked and checked<len(components) else 'up_to_date' if checked else 'check_failed'
        if checked:provenance.update(github_retry_at_ms=0,github_rate_limit_count=0)
        self.save(state=state,plan_id=identifier,components=components,last_check=int(time.time()*1000),**provenance)
        if not checked:
            self.prune_plans();self.report()
            limited=next((e for e in failures if isinstance(e,GitHubRateLimited)),None)
            if limited:raise limited
            raise ComponentChecksFailed('No enrolled component could be checked')
        self.prune_plans();self.report();return plan
    def prune_plans(self):
        keep={self.state.get('plan_id'),self.state.get('rollback_plan_id'),self.state.get('discovery_plan_id')}
        if self.state.get('transaction'):keep.add(self.state['transaction']['plan_id'])
        root=self.root/'plans'
        if not root.is_dir() or root.is_symlink():return
        folders=[]
        for folder in root.iterdir():
            try:uuid.UUID(folder.name)
            except ValueError:continue
            if folder.is_dir() and not folder.is_symlink():folders.append(folder)
        keep.update(p.name for p in sorted(folders,key=lambda p:p.stat().st_mtime_ns,reverse=True)[:RETAINED_PLANS])
        # Retain dependencies of every retained plan, including active rollback
        # and scheduled-discovery proofs. No transaction can lose its backup.
        pending=list(keep);by_id={p.name:p for p in folders}
        while pending:
            identifier=pending.pop();folder=by_id.get(identifier)
            if folder is None or not (folder/'plan.json').is_file():continue
            try:
                if (folder/'plan.json').is_symlink():return
                dependency=read(folder/'plan.json').get('discovery_plan_id')
            except (OSError,ValueError):return  # Retain evidence rather than guess a dependency.
            if dependency and dependency not in keep:keep.add(dependency);pending.append(dependency)
        for folder in folders:
            if folder.name not in keep:shutil.rmtree(folder)
    def maintenance(self):
        now=time.time()
        previous=getattr(self,'_maintenance_at',None)
        if previous is not None and now-previous<3600:return
        prune_stale_temps(self.root,now)
        prune_receipts(self.root/'participant-failures')
        self.prune_plans()
        self._maintenance_at=now
    def allowed(self,policy,agent):
        current=self.api()['policy']
        if current['revision']!=policy['revision'] or agent and not current['agent_initiated']:raise ValueError('update_policy_changed')
    @contextlib.contextmanager
    def drained(self,policy,agent,scope=None):
        scope=scope or self.full_restart_scope()
        locks=[];self._drain_active=scope['instance']
        try:
            self.save(state='waiting_for_idle');deadline=time.monotonic()+1800
            while True:
                self.allowed(policy,agent);status=self.report(drain=scope['instance']);busy=status['active_prompts'] if scope['instance'] else 0
                for path in scope['slack_homes']:
                    h=Path(path);write(h/'updates/drain.json',{'expires_at':int(time.time()*1000)+60000,'plan_id':self.state['plan_id']})
                    with contextlib.closing(sqlite3.connect('file:'+str(h/'state.sqlite3')+'?mode=ro',uri=True)) as db:
                        busy+=db.execute("SELECT (SELECT count(*) FROM jobs WHERE status='running')+(SELECT count(*) FROM outbox WHERE status IN ('ready','sending','uncertain'))").fetchone()[0]
                if not busy:
                    if os.name!='nt':
                        import fcntl
                        for path in scope['slack_homes']:
                            f=(Path(path)/'updates/admission.lock').open('rb');fcntl.flock(f,fcntl.LOCK_EX);locks.append(f)
                    # Recheck after admission locks; a prompt may have entered just
                    # before the drain signal was published.
                    if self.report(drain=scope['instance'])['active_prompts']==0 or not scope['instance']:
                        pending=0
                        for path in scope['slack_homes']:
                            with contextlib.closing(sqlite3.connect('file:'+str(Path(path)/'state.sqlite3')+'?mode=ro',uri=True)) as db:
                                pending+=db.execute("SELECT (SELECT count(*) FROM jobs WHERE status='running')+(SELECT count(*) FROM outbox WHERE status IN ('ready','sending','uncertain'))").fetchone()[0]
                        if not pending:break
                    for f in locks:f.close()
                    locks=[]
                if time.monotonic()>deadline:raise ValueError('work_did_not_drain')
                time.sleep(1)
            yield
        finally:
            self._drain_active=False
            for f in locks:f.close()
            for path in scope['slack_homes']:write(Path(path)/'updates/drain.json',{'expires_at':0})
            try:self.report(drain=False)
            except Exception:pass
    def replace(self,source,dest):
        dest=Path(dest);temp=dest.with_name(dest.name+'.update-'+uuid.uuid4().hex)
        try:
            shutil.copyfile(source,temp);temp.chmod(0o755)
            with temp.open('r+b') as f:os.fsync(f.fileno())
            os.replace(temp,dest)
        finally:temp.unlink(missing_ok=True)
    @staticmethod
    def installed_inventory(plan,rolled_back=False):
        # The plan is an immutable before/after receipt used for rollback. The
        # live status must describe the installation AFTER successful verification.
        parts=json.loads(json.dumps(plan['components']))
        if not rolled_back:
            for part in parts:
                if not part['available']:continue
                part['version']=part.get('target_version',part.get('version','unknown'))
                if 'sha256' in part:part['installed_sha256']=part['sha256']
                part['available']=False
                part['reason']='installed_and_verified'
        return parts
    def rollback(self,plan):
        # Old interrupted plans actually stopped every registered service.
        scope=plan.get('restart_scope') or self.full_restart_scope()
        if 'restart_scope' in plan and scope!=self.restart_scope(plan):raise ValueError('restart_scope_changed')
        folder=self.root/'plans'/plan['id'];self.validate_provider_plans(plan);self.save(state='rolling_back',cutover_at=int(time.time()*1000));self.control('stop',scope)
        expected={}
        for p in self.c['components']:
            if p.get('provider','github')=='github':
                backup=folder/(p['id']+'.previous');expected[p['id']]=plan['previous'][p['id']]
                if digest(backup)!=expected[p['id']]:raise ValueError('rollback_digest_mismatch')
                part=next(x for x in plan['components'] if x['id']==p['id'])
                if part['available'] or 'restart_scope' not in plan:self.replace(backup,p['binary'])
            elif p['id'] in plan.get('provider_attempts',[x['id'] for x in plan['components'] if x['available']]):self.provider_call(p,'rollback',folder)
        self.control('start',scope);self.provider_verify(plan);self.health(expected,scope)
        tx=self.state.get('transaction')
        if tx:self.transaction_save(tx,phase='restoring_checks',outcome='rolled_back')
        self.save(state='verifying' if tx else 'rolled_back',rollback_plan_id=None,components=self.installed_inventory(plan,rolled_back=True));self.report()
    def validate_provider_plans(self,plan):
        folder=self.root/'plans'/plan['id']
        for p in self.c['components']:
            if p.get('provider')=='command' and p.get('protocol')==2:
                part=next(x for x in plan['components'] if x['id']==p['id'])
                if part.get('check_error') and not part['available'] and p['id'] not in plan.get('provider_attempts',[]):continue
                if digest(folder/(p['id']+'.provider.json'))!=part['provider_plan_sha256']:raise ValueError('provider_plan_changed')
    def apply_components(self,plan,policy,agent=False,rollback=False,scheduled=False):
        folder=self.root/'plans'/plan['id'];self.save(plan_id=plan['id'])
        if not rollback and not any(p['available'] for p in plan['components']):self.save(state='up_to_date');return
        if not rollback and plan['policy_revision']!=policy['revision']:raise ValueError('plan_policy_changed')
        scope=(plan.get('restart_scope') or self.full_restart_scope()) if rollback else self.restart_scope(plan)
        if not rollback:
            if 'restart_scope' in plan and plan['restart_scope']!=scope:raise ValueError('restart_scope_changed')
            plan['restart_scope']=scope
            write(folder/'plan.json',plan)
        with self.drained(policy,agent,scope):
            self.allowed(policy,agent)
            if scheduled and policy['install']=='window' and not self.in_window(policy):raise ValueError('update_window_ended_before_idle')
            if rollback:
                if 'previous' not in plan:raise ValueError('plan_has_no_installed_version_to_rollback')
                for p in self.c['components']:
                    if p.get('provider','github')!='github':continue
                    part=next(x for x in plan['components'] if x['id']==p['id'])
                    expected=part['sha256'] if part['available'] else part['installed_sha256']
                    if digest(p['binary'])!=expected:raise ValueError('installed_binary_changed')
                self.save(service_snapshot=self.service_snapshot(scope))
                tx=self.state.get('transaction')
                if tx:self.transaction_save(tx,phase='cutover')
                self.rollback(plan);return
            self.validate_provider_plans(plan)
            previous={};expected={}
            for p in self.c['components']:
                if p.get('provider','github')!='github':continue
                part=next(x for x in plan['components'] if x['id']==p['id'])
                previous[p['id']]=digest(p['binary'])
                if previous[p['id']]!=part['installed_sha256']:raise ValueError('installed_binary_changed')
                if part['available'] and digest(folder/(p['id']+'.candidate'))!=part['sha256']:raise ValueError('candidate_digest_mismatch')
                shutil.copyfile(p['binary'],folder/(p['id']+'.previous'))
                expected[p['id']]=part['sha256'] if part['available'] else previous[p['id']]
            plan['previous']=previous;plan['provider_attempts']=[];write(folder/'plan.json',plan)
            tx=self.state.get('transaction')
            if tx:self.transaction_save(tx,phase='cutover')
            # State survives both instance restarts and helper interruption.
            self.save(state='stopping',service_snapshot=self.service_snapshot(scope),cutover_at=int(time.time()*1000));self.report(drain=scope['instance'])
            try:
                self.control('stop',scope);self.save(state='swapping')
                for p in self.c['components']:
                    part=next(x for x in plan['components'] if x['id']==p['id'])
                    if part['available']:
                        if p.get('provider','github')=='github':self.replace(folder/(p['id']+'.candidate'),p['binary'])
                        else:
                            plan.setdefault('provider_attempts',[]).append(p['id']);write(folder/'plan.json',plan)
                            self.provider_call(p,'apply',folder)
                self.control('start',scope);self.save(state='verifying');self.provider_verify(plan);self.health(expected,scope)
                self.save(state='verifying' if self.state.get('transaction') else 'succeeded',rollback_plan_id=plan['id'],installed_at=int(time.time()*1000),components=self.installed_inventory(plan));self.report()
            except BaseException:
                try:self.rollback(plan)
                except BaseException:self.save(state='recovery_required');raise
                raise
    def registration_digest(self):
        return hashlib.sha256(json.dumps(self.c,sort_keys=True,separators=(',',':')).encode()).hexdigest()
    def selected_participants(self,plan):
        changed={p['id'] for p in plan['components'] if p['available']}
        return [p for p in self.c.get('participants',[]) if changed.intersection(p['components'])]
    def participant_call(self,p,action,tx,outcome):
        file=self.participant_context(p,tx)
        env={**os.environ,'CONSTELLATION_UPDATE_PLAN':str(file),'CONSTELLATION_UPDATE_OUTCOME':outcome,'CONSTELLATION_UPDATE_TRANSACTION':tx['id']}
        # Verification may replay a large saved conversation. Never send a prompt
        # or create a replacement session to make a compatibility probe pass.
        try:
            data=run(p['commands'][action],timeout=300 if action=='verify' else 30,env=env)
            if len(data)>65536:raise ValueError('participant_response_limit')
            value=json.loads(data)
            key={'prepare':'ready','verify':'verified','restore':'restored'}[action]
            if not isinstance(value.get(key),bool):raise ValueError('invalid_participant_response')
            return value[key]
        finally:prune_receipts(self.root/'participant-failures')
    def participant_context(self,p,tx):
        file=Path(tx['directory'])/(p['id']+'.json')
        if digest(file)!=tx['contexts'][p['id']]:raise ParticipantIntegrityError('participant_context_changed')
        return file
    def transaction_save(self,tx,**values):
        tx.update(values);self.save(transaction=tx)
    def defer_recovery(self,tx):
        count=tx.get('recovery_failures',0)+1
        delay=RECOVERY_DELAYS[min(count-1,len(RECOVERY_DELAYS)-1)]
        self.transaction_save(tx,recovery_failures=count,next_retry_at_ms=int((time.time()+delay)*1000))
        self.save(state='recovery_required',error='Update recovery is retrying with backoff; inspect participant warnings and transaction progress.')
        prune_receipts(self.root/'participant-failures')
    def verify_settled_components(self,tx):
        """Release a secondary outage only after independent core verification.

        Never used during cutover: a partial component apply/rollback, changed
        registration, lost backup or failed provider verification keeps its lock.
        Uptime is not a restart witness after several minutes of recovery.
        """
        if tx['phase'] not in ('restoring_checks','restoring'):raise ValueError('component_recovery_required')
        plan=read(self.root/'plans'/tx['plan_id']/'plan.json')
        if plan.get('registration_sha256',self.registration_digest())!=self.registration_digest():raise ValueError('update_enrollment_changed')
        outcome=tx['outcome']
        if outcome not in ('applied','rolled_back','unchanged'):raise ValueError('unknown_recovery_outcome')
        self.validate_provider_plans(plan)
        expected={}
        for p in self.c['components']:
            if p.get('provider','github')!='github':continue
            part=next(x for x in plan['components'] if x['id']==p['id'])
            if outcome=='rolled_back':
                expected[p['id']]=plan['previous'][p['id']]
                if digest(self.root/'plans'/plan['id']/(p['id']+'.previous'))!=expected[p['id']]:raise ValueError('rollback_digest_mismatch')
            else:expected[p['id']]=part['sha256'] if outcome=='applied' and part['available'] else part['installed_sha256']
        self.provider_verify(plan)
        self.health(expected,{'instance':False,'services':[],'slack_homes':[]})
    def restore_participant(self,p,action,tx,outcome):
        self.participant_context(p,tx)
        key=p['id']+':'+action;failures=tx.get('participant_failures',{})
        # A failed applied-version continuity check must trigger rollback, not
        # become a warning. Restore itself is idempotent and may lose its reply.
        degradable=outcome in ('rolled_back','unchanged') or action=='restore'
        if failures.get(key,0)<PARTICIPANT_RETRIES or not degradable:
            try:
                if not self.participant_call(p,action,tx,outcome):
                    raise ValueError('participant_continuity_failed' if action=='verify' else 'participant_restore_incomplete')
                warnings=self.state.get('participant_warnings',[])
                remaining=[x for x in warnings if (x['id'],x['action'])!=(p['id'],action)]
                if remaining!=warnings:self.save(participant_warnings=remaining)
                return True
            except ParticipantIntegrityError:raise
            except Exception:
                if not degradable:raise
                failures={**failures,key:min(failures.get(key,0)+1,PARTICIPANT_RETRIES)}
                self.transaction_save(tx,participant_failures=failures)
                if failures[key]<PARTICIPANT_RETRIES:raise
        self.verify_settled_components(tx)
        warning={'id':p['id'],'action':action,'attempts':failures[key],
                 'transaction_id':tx['id'],'outcome':outcome,
                 'message':'Participant remains degraded after bounded retries; component state and core Instance verified. No successful participant acknowledgment is claimed.'}
        warnings=[x for x in self.state.get('participant_warnings',[]) if (x['id'],x['action'])!=(p['id'],action)]
        self.save(participant_warnings=(warnings+[warning])[-32:])
        return False
    def restore_participants(self,tx,outcome):
        # Persist verification separately: a restored listener can perform real
        # work, so recovery after this boundary MUST NOT undo the release.
        if tx['phase']!='restoring':
            for p in tx['participants']:
                if p['id'] in tx['attempted']:self.restore_participant(p,'verify',tx,outcome)
            self.transaction_save(tx,phase='restoring',outcome=outcome)
        self.report(drain=False)
        for p in reversed(tx['participants']):
            if p['id'] not in tx['attempted'] or p['id'] in tx.get('restored',[])+tx.get('released_degraded',[]):continue
            field='restored' if self.restore_participant(p,'restore',tx,outcome) else 'released_degraded'
            self.transaction_save(tx,**{field:tx.get(field,[])+[p['id']]})
        degraded=any(x['transaction_id']==tx['id'] for x in self.state.get('participant_warnings',[]))
        self.save(transaction=None,state='degraded' if degraded else {'applied':'succeeded','rolled_back':'rolled_back','unchanged':'failed'}[outcome],
                  recovery_outcome=outcome,error=None)
        self.report()
    def recover_transaction(self):
        tx=self.state.get('transaction')
        if not tx:return True
        if tx.get('next_retry_at_ms',0)>int(time.time()*1000):return False
        plan=read(self.root/'plans'/tx['plan_id']/'plan.json')
        outcome=tx.get('outcome','unchanged')
        if tx['phase']=='cutover':
            self.rollback(plan);outcome='rolled_back'
            self.transaction_save(tx,phase='restoring_checks',outcome=outcome)
        elif tx['phase']=='preparing':
            self.transaction_save(tx,phase='restoring_checks',outcome=outcome)
        elif tx['phase'] not in ('restoring_checks','restoring'):
            raise ValueError('unknown_transaction_phase')
        try:self.restore_participants(tx,outcome)
        except Exception:
            # A restart between component verification and experience checks
            # must retain the same rollback behavior as uninterrupted apply.
            if outcome!='applied' or tx['phase']!='restoring_checks':raise
            self.transaction_save(tx,phase='cutover')
            self.rollback(plan)
            self.transaction_save(tx,phase='restoring_checks',outcome='rolled_back')
            self.restore_participants(tx,'rolled_back')
        return True
    def apply(self,plan,policy,agent=False,rollback=False,scheduled=False):
        with self.reporting():return self.transaction_apply(plan,policy,agent,rollback,scheduled)
    def transaction_apply(self,plan,policy,agent=False,rollback=False,scheduled=False):
        if rollback and 'when_idle_components' in self.c and 'previous' not in plan:
            raise ValueError('plan_has_no_installed_version_to_rollback')
        if not scheduled and not rollback and 'when_idle_components' in self.c:
            if plan['id'] != self.state.get('plan_id') or 'when_idle_components' in plan:
                raise ValueError('fresh_full_check_required_before_apply')
        if scheduled and ('when_idle_components' in plan or policy['install'] == 'on_request'):
            selected = self.when_idle_components(policy)
            if (not selected or plan.get('when_idle_components') != selected
                    or plan['id'] != self.state.get('plan_id')
                    or not plan.get('discovery_plan_id') or plan['discovery_plan_id'] != self.state.get('discovery_plan_id')
                    or plan.get('policy_revision') != policy['revision']
                    or plan.get('registration_sha256') != self.registration_digest()
                    or any(p['available'] and p['id'] not in selected for p in plan['components'])):
                raise ValueError('invalid_scheduled_component_plan')
            discovery_path = self.root/'plans'/plan['discovery_plan_id']/'plan.json'
            if digest(discovery_path) != plan.get('discovery_plan_sha256'):
                raise ValueError('scheduled_discovery_changed')
        if not rollback and not any(p['available'] for p in plan['components']):
            self.save(state='degraded' if any(p.get('check_error') for p in plan['components']) else 'up_to_date');return
        if plan.get('created_at',0)<self.state.get('enrolled_at',0):raise ValueError('plan_predates_enrollment')
        if plan.get('registration_sha256',self.registration_digest())!=self.registration_digest():raise ValueError('update_enrollment_changed')
        participants=self.selected_participants(plan)
        if plan.get('participants',participants)!=participants:raise ValueError('update_participants_changed')
        # A transaction is fresh even when explicitly rolling back an old plan.
        identifier=str(uuid.uuid4());directory=self.root/'plans'/plan['id']/'transactions'/identifier
        tx={'id':identifier,'plan_id':plan['id'],'directory':str(directory),'phase':'preparing','participants':participants,'attempted':[],'contexts':{},'restored':[],'outcome':'unchanged'}
        for p in participants:
            file=directory/(p['id']+'.json')
            write(file,{'id':plan['id'],'participant':p['id'],'plan':{'schema':1,'transaction_id':identifier,'operation':'rollback' if rollback else 'apply','components':[x['id'] for x in plan['components'] if x['available']],'restart_scope':self.restart_scope(plan)}})
            tx['contexts'][p['id']]=digest(file)
        self.save(plan_id=plan['id'],transaction=tx,state='waiting_for_idle')
        try:
            deadline=time.monotonic()+1800
            for p in participants:
                self.transaction_save(tx,attempted=tx['attempted']+[p['id']])
                while True:
                    self.allowed(policy,agent);self.report()
                    if self.participant_call(p,'prepare',tx,'unchanged'):break
                    if time.monotonic()>deadline:raise ValueError('experience_did_not_drain')
                    time.sleep(2)
            # apply_components persists complete backups before setting cutover.
            self.apply_components(plan,policy,agent,rollback,scheduled)
            outcome='rolled_back' if rollback else 'applied'
            self.transaction_save(tx,phase='restoring_checks',outcome=outcome)
            self.restore_participants(tx,outcome)
        except BaseException:
            # If a restore lost its acknowledgment, listeners may already be
            # active. Retain the verified release and recover restoration only.
            if self.state.get('transaction') is None:raise
            if tx['phase']=='restoring' or (tx.get('outcome')!='applied' and tx.get('participant_failures')):
                self.defer_recovery(tx);raise
            try:
                if tx.get('outcome')=='applied':
                    self.transaction_save(tx,phase='cutover')
                    self.rollback(plan)
                outcome='rolled_back' if tx.get('outcome')=='rolled_back' or self.state['state']=='rolled_back' else 'unchanged'
                if self.state['state']=='recovery_required':raise ValueError('component_recovery_required')
                self.transaction_save(tx,phase='restoring_checks',outcome=outcome)
                self.restore_participants(tx,outcome)
            except BaseException:self.defer_recovery(tx)
            raise
    def finish_request(self,identifier):
        # Persist completion before acknowledging it over a connection that may
        # disappear during restart. A retried request cannot repeat a cutover.
        completed=self.state.get('completed_requests',[])
        self.save(completed_requests=(completed+[identifier])[-32:],active_request=None)
        self.report(finished=identifier)
    @staticmethod
    def in_window(policy):return (time.gmtime().tm_hour-policy['window_start_utc'])%24<policy['window_hours']
    def add_connection(self,catalog,command,saved,journal):
        service=next((s for s in catalog['services'] if s['id']==command.get('service_id') and s.get('add',{}).get('revision')==command['revision']),None)
        if not service:raise ValueError('add_enrollment_changed')
        fingerprint=hashlib.sha256(json.dumps(service,sort_keys=True).encode()).hexdigest()
        if saved and saved['entry_sha256']!=fingerprint:raise ValueError('add_enrollment_changed')
        action='status' if saved else 'add'
        if not saved:write(journal,{'schema':1,'command':command,'entry_sha256':fingerprint})
        payload={'schema':1,'action':action,'service_id':service['id'],'revision':command['revision'],'request_id':command['request_id'],'values':command.get('values',{})}
        result={'service_id':service['id'],'request_id':command['request_id'],'state':'unknown','settled':False,'message':'Setup is being reconciled without repeating it.'}
        try:
            with tempfile.TemporaryFile() as output:
                process=subprocess.run(service['add_commands'][action],input=json.dumps(payload).encode(),stdout=output,stderr=subprocess.DEVNULL,timeout=30,creationflags=child_creationflags())
                if process.returncode or output.tell()>65536:raise ValueError('add_command_failed')
                output.seek(0);received=json.load(output)
            if set(received)-{'schema','service_id','request_id','state','settled','message','connection'} or received.get('schema')!=1 or received.get('service_id')!=service['id'] or received.get('request_id')!=command['request_id'] or received.get('state') not in ['saved','busy','unknown','failed'] or not isinstance(received.get('settled'),bool) or not isinstance(received.get('message',''),str) or len(received.get('message',''))>1000:raise ValueError('invalid_add_result')
            result={k:received.get(k,'') for k in ['service_id','request_id','state','settled','message']}
            if received['settled'] and received['state']=='saved':
                entry=received['connection']
                if entry.get('service')!=service['id']:raise ValueError('wrong_added_service')
                # Only this fixed domain provider may enroll its own returned connection.
                current=load_registration(self.registration)
                current_catalog=current['service_connections']
                if next((s for s in current_catalog['services'] if s['id']==service['id']),None)!=service:raise ValueError('add_enrollment_changed')
                old=next((c for c in current_catalog['connections'] if c['id']==entry['id']),None)
                if old is not None and old!=entry:raise ValueError('saved_connection_conflict')
                if old is None:current_catalog['connections'].append(entry)
                validate_service_connections(current_catalog)
                if old is None:write(self.registration,current)
                self.c=current;catalog.clear();catalog.update(current_catalog)
                result['connection_id']=entry['id']
        except Exception:
            result={'service_id':service['id'],'request_id':command['request_id'],'state':'unknown','settled':False,'message':'Setup needs reconciliation; no command has been repeated.'}
        return result

    def connection_tick(self):
        catalog=self.c.get('service_connections')
        journal=self.root/'connection-operation.json'
        if not catalog:return journal.exists()
        outbox=self.root/'connection-report.json'
        if outbox.exists():
            self.api('service-connections/report',read(outbox));outbox.unlink()
        snapshot=self.api('service-connections')
        operation=snapshot.get('request');command=operation.get('command') if operation else None
        saved=read(journal) if journal.exists() else None
        if saved:
            if command and command!=saved['command']:raise ValueError('connection_operation_changed')
            command=saved['command']
        adding=command and command['action']=='add'
        add_result=self.add_connection(catalog,command,saved,journal) if adding else None
        observations=[]
        for entry in catalog['connections']:
            request_id=command['request_id'] if command and not adding and command['connection_id']==entry['id'] else None
            public={k:entry[k] for k in ['id','service','label','revision','context_provider_ids']}
            if entry.get('settings_url'):public['settings_url']=entry['settings_url']
            if saved and not adding and request_id and saved['entry_sha256']!=hashlib.sha256(json.dumps(entry,sort_keys=True).encode()).hexdigest():raise ValueError('connection_enrollment_changed')
            try:result=connection_call(entry,'status',request_id)
            except Exception:result={'state':'unknown','request_id':request_id,'settled':False,'message':'Connection status is unavailable; no action has been repeated.'}
            public.update({k:result.get(k,False if k in ['settled','context_ready','context_quiesced','failed'] else '') for k in ['state','request_id','settled','message','context_ready','context_quiesced','failed']});observations.append(public)
        if command and not adding:
            entry=next((e for e in catalog['connections'] if e['id']==command['connection_id'] and e['revision']==command['revision']),None)
            if not entry:raise ValueError('connection_enrollment_changed')
            expected='connected' if command['action']=='connect' else 'disconnected'
            observed=next(e for e in observations if e['id']==entry['id'])
            complete=observed['settled'] and (observed['state']==expected or observed.get('failed') and observed['state'] in ['connected','disconnected']) and observed['request_id']==command['request_id']
            if not saved and not complete:
                observed.update(state='busy',settled=False,context_ready=False,context_quiesced=False,failed=False,message='Connection change is starting.')
                gate_report={'schema':1,'services':[{k:v for k,v in service.items() if k!='add_commands'} for service in catalog['services']],'connections':observations}
                write(outbox,gate_report);self.api('service-connections/report',gate_report);outbox.unlink()
                write(journal,{'schema':1,'command':command,'entry_sha256':hashlib.sha256(json.dumps(entry,sort_keys=True).encode()).hexdigest()})
                try:
                    result=connection_call(entry,command['action'],command['request_id'])
                    observed.update({k:result.get(k,False if k in ['context_ready','context_quiesced','failed'] else '') for k in ['state','request_id','settled','message','context_ready','context_quiesced','failed']})
                except Exception:observed.update(state='unknown',settled=False,context_ready=False,message='Connection operation needs reconciliation; its status will be checked without repeating it.')
        body={'schema':1,'services':[{k:v for k,v in s.items() if k!='add_commands'} for s in catalog['services']],'connections':observations}
        if add_result:body['add_result']=add_result
        # Persist and acknowledge context readiness before ANY subsequent domain status phase.
        write(outbox,body)
        result=self.api('service-connections/report',body);outbox.unlink()
        pending=result.get('request')
        if command and not pending:
            terminal=add_result if adding else next((e for e in observations if e['id']==command['connection_id']),{})
            expected='saved' if adding else 'connected' if command['action']=='connect' else 'disconnected'
            if terminal.get('settled') and terminal.get('request_id')==command['request_id'] and (terminal.get('state')==expected or (terminal.get('state')=='failed' if adding else terminal.get('failed') and terminal.get('state') in ['connected','disconnected'])):
                journal.unlink(missing_ok=True)
                if adding:self.save(state='idle',last_check=0) # Added enrollment invalidates frozen update plans.
            else:return True
        return bool(pending or journal.exists())

    def tick(self):
        if self.state.get('helper_refresh'):
            self.finish_helper_refresh();return
        if self.state.get('enrollment'):
            # A crashed installer may have published only part of its helper
            # set. Report retained state, but admit nothing until the same
            # explicit enrollment finishes its journaled publication.
            self.report();return
        try:self.maintenance()
        except OSError:pass  # Best-effort housekeeping must not prevent rollback.
        if self.state.get('transaction'):
            try:
                if not self.recover_transaction():self.report();return
                if self.state.get('active_request'):self.finish_request(self.state['active_request'])
            except Exception:
                tx=self.state.get('transaction')
                if tx:self.defer_recovery(tx)
                self.report();return
        # Older helpers could lose their retry path by replacing a critical state
        # with recovery_required. Retry the retained rollback, never a new apply.
        if self.state['state'] in CRITICAL or self.state['state']=='recovery_required' and self.state.get('plan_id'):
            retry=self.state.get('component_recovery') or {}
            if retry.get('next_retry_at_ms',0)>int(time.time()*1000):self.report();return
            try:self.rollback(read(self.root/'plans'/self.state['plan_id']/'plan.json'))
            except Exception:
                count=retry.get('failures',0)+1
                delay=RECOVERY_DELAYS[min(count-1,len(RECOVERY_DELAYS)-1)]
                self.save(state='recovery_required',component_recovery={'failures':count,'next_retry_at_ms':int((time.time()+delay)*1000)},
                          error='Interrupted component update is retrying rollback with backoff.');self.report();return
            self.save(component_recovery=None)
            if self.state.get('active_request'):self.finish_request(self.state['active_request'])
        elif self.state.get('active_request') and self.state['state'] in ['succeeded','rolled_back']:
            self.finish_request(self.state['active_request'])
        if self.state['state']!='recovery_required' and self.connection_tick():
            self.report();return
        status=self.report();policy=status['policy'];request=status.get('request')
        active=request and request.get('pending')
        if active:
            if request['id'] in self.state.get('completed_requests',[]):self.report(finished=request['id']);return
            action=request['action'];agent=request['actor']=='agent'
            try:
                if self.state['state']=='recovery_required' and action!='rollback':raise ValueError('recovery_required_before_new_update')
                if request['policy_revision']!=policy['revision']:raise ValueError('queued_request_policy_changed')
                if agent and not policy['agent_initiated']:raise ValueError('agent_updates_disabled')
                self.save(active_request=request['id'])
                if action in ['check','plan','update']:plan=self.plan(policy)
                else:plan=read(self.root/'plans'/str(uuid.UUID(request['plan_id']))/'plan.json')
                if action in ['apply','update','rollback']:self.apply(plan,policy,agent,action=='rollback')
            except GitHubRateLimited as e:
                self.defer_github_check(e,int(time.time()*1000))
            except Exception as e:
                if self.state['state'] not in ['recovery_required','rolled_back','degraded','check_failed']:self.save(state='failed')
                self.save(error=type(e).__name__+': '+str(e)[:160])
            self.finish_request(request['id'])
            return
        if self.state['state']=='recovery_required':return
        now=int(time.time()*1000)
        retry=self.state.get('github_retry_at_ms',0)
        if retry>now:return
        selected = self.when_idle_components(policy)
        if policy['check_minutes'] and (now-self.state.get('last_check',0)>=policy['check_minutes']*60000 or retry):
            try:
                if selected is None:
                    self.plan(policy)
                else:
                    self.plan(policy, when_idle_components=selected)
            except GitHubRateLimited as e:self.defer_github_check(e,now);self.report();return
            except Exception as e:self.save(state='check_failed',last_check=now,error=type(e).__name__+': '+str(e)[:160]);self.report();return
        if self.state['state'] != 'available':
            return
        if selected is None and (policy['install'] == 'on_request'
                                 or (policy['install'] != 'when_idle' and not self.in_window(policy))):
            return
        try:
            plan = read(self.root/'plans'/self.state['plan_id']/'plan.json')
            # An ordinary Check can leave a full offer for the owner. Only the
            # next scheduled check may create a plan for idle subset admission.
            if selected is not None and plan.get('when_idle_components') != selected:
                return
            self.apply(plan,policy,scheduled=True)
        except Exception as e:
            if self.state['state'] not in ['recovery_required','rolled_back']:self.save(state='failed')
            self.save(error=type(e).__name__+': '+str(e)[:160]);self.report()
    def helper_supports_registration(self, source):
        """An older exported Worker must not drop the installed idle selection."""
        if 'when_idle_components' not in self.c:
            return True
        import ast
        for node in ast.parse(source).body:
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                target = node.targets[0]
                if isinstance(target, ast.Name) and target.id == 'WHEN_IDLE_COMPONENTS_VERSION':
                    return (isinstance(node.value, ast.Constant)
                            and type(node.value.value) is int
                            and node.value.value == WHEN_IDLE_COMPONENTS_VERSION)
        return False

    def refresh_helper(self):
        if self.c.get('management'):
            exported=management_call(self.c,'export',known_sha256=self.state.get('helper_instance_sha256'))
            current=exported.get('binary_sha256','')
            if not re.fullmatch('[0-9a-f]{64}',current) or not isinstance(exported.get('supported'),bool):raise ValueError('invalid_helper_export')
            if self.state.get('helper_instance_sha256')==current:return
            if not exported['supported']:
                self.save(helper_instance_sha256=current);return
            files=exported.get('files')
            decoded = validate_helper_files(self.root,files)
            if not self.helper_supports_registration(decoded['worker.py']):
                self.save(helper_instance_sha256=current);return
            if all((self.root/name).is_file() and base64.b64encode((self.root/name).read_bytes()).decode()==content for name,content in files.items()):
                self.save(helper_instance_sha256=current);return
            self.save(helper_refresh={'binary_sha256':current,'files':files})
            self.finish_helper_refresh();return
        component=next((c for c in self.c['components'] if c.get('kind')=='instance'),None)
        if component is None:return
        current=digest(component['binary'])
        if self.state.get('helper_instance_sha256')==current:return
        # A newer host helper can bootstrap an older compatible Instance. Do
        # not replace it with the old embedded helper before the host upgrade.
        if version(run([component['binary'],'--version']).decode()) < (0,20,2):
            self.save(helper_instance_sha256=current);return
        exported=self.root/'worker-next.py'
        run([component['binary'],'export-update-helper','--path',exported])
        if not self.helper_supports_registration(exported.read_bytes()):
            exported.unlink()
            self.save(helper_instance_sha256=current);return
        same=digest(exported)==digest(Path(__file__))
        run([component['binary'],'export-update-support','--directory',self.root])
        self.save(helper_instance_sha256=current)
        if same:exported.unlink();return
        target=Path(__file__);os.replace(exported,target)
        os.execv(sys.executable,[sys.executable,'-I',str(target),'--registration',str(self.root/'registration.json')])
    def finish_helper_refresh(self):
        pending=self.state['helper_refresh']
        if not self.c.get('management') or not re.fullmatch('[0-9a-f]{64}',pending.get('binary_sha256','')):raise ValueError('invalid_pending_helper_refresh')
        if 'when_idle_components' in self.c:
            worker = base64.b64decode(pending['files']['worker.py'],validate=True)
            if not self.helper_supports_registration(worker):
                # The journal can already cover partially published files. Keep
                # it for recovery and never admit work from mixed generations.
                raise ValueError('pending_helper_missing_scoped_idle_support')
        publish_helper_files(self.root,pending['files'])
        self.state.pop('helper_refresh')
        self.save(helper_instance_sha256=pending['binary_sha256'])
        try:os.execv(sys.executable,[sys.executable,'-I','-X','utf8',str(self.root/'worker.py'),'--registration',str(self.registration)])
        except OSError as error:
            # Publication is complete, but this process still runs the old
            # module. Exit for the ordinary service manager to load the new
            # helper; never catch this in serve() and admit mixed generations.
            raise SystemExit('updated_helper_restart_required') from error
    def serve(self):
        while True:
            try:
                with enrollment_guard(self.root):
                    try:
                        self.tick()
                        if not self.state.get('enrollment') and self.enrollment_ready():self.refresh_helper()
                    except Exception:self.save(last_error_at=int(time.time()*1000))
            except LockBusy:
                # The installer has closed admission between whole cycles.
                # Unsettled work retains this process and its singleton lock;
                # the installer must refuse it without stopping the helper.
                if self.enrollment_ready():raise EnrollmentYield('idle_helper_yielding_for_enrollment')
            time.sleep(5)

@contextlib.contextmanager
def _owner_lock(root,name):
    root.mkdir(parents=True,exist_ok=True,mode=0o700)
    with (root/name).open('a+b') as f:
        if os.name=='nt':
            import msvcrt
            f.seek(0);f.write(b'0');f.flush();f.seek(0)
        else:
            import fcntl
        try:
            if os.name=='nt':
                msvcrt.locking(f.fileno(),msvcrt.LK_NBLCK,1)
            else:
                fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except OSError as error:
            if error.errno not in (errno.EACCES,errno.EAGAIN):raise
            raise LockBusy(error.errno,'installation_lock_busy') from error
        yield

@contextlib.contextmanager
def single_worker(root):
    with _owner_lock(Path(root),'worker.lock'):yield

@contextlib.contextmanager
def enrollment_guard(root):
    with _owner_lock(Path(root),'enrollment.lock'):yield

def run_worker(registration,once=False):
    # Registration may live outside the state directory. Discover the lock root,
    # then reload and check that binding before reading the mutable journal.
    root=Path(load_registration(registration)['state']).resolve()
    with contextlib.ExitStack() as ownership:
        while True:
            # A duplicate startup must refuse on the lifetime singleton before
            # touching admission; otherwise it could make the existing helper
            # mistake this startup for an installer and yield unnecessarily.
            candidate=contextlib.ExitStack()
            candidate.enter_context(single_worker(root))
            try:
                admission=enrollment_guard(root)
                admission.__enter__()
            except LockBusy:
                # The installer has already retired the previous helper. Do
                # not hold its singleton while waiting for publication/start.
                candidate.close();time.sleep(.05);continue
            except BaseException:
                candidate.close();raise
            ownership.callback(candidate.close)
            try:
                w=Worker(registration,locked_root=root)
                if once:w.tick();return
            finally:admission.__exit__(*sys.exc_info())
            break
        w.serve()

if __name__=='__main__':
    os.umask(0o077);p=argparse.ArgumentParser(description=__doc__);p.add_argument('--registration',required=True,type=Path);p.add_argument('--once',action='store_true');a=p.parse_args()
    run_worker(a.registration,a.once)
