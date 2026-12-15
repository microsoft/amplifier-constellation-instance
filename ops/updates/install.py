#!/usr/bin/env python3
"""Register this installation's independent update helper (owner/admin operation)."""
import argparse, contextlib, hashlib, importlib.util, json, os, pathlib, platform, plistlib, shutil, subprocess, sys, tempfile, time, uuid
from pathlib import Path
ENROLLMENT_TIMEOUT = 30

def run(*args):return subprocess.run([str(a) for a in args],check=True,capture_output=True,text=True,creationflags=subprocess.CREATE_NO_WINDOW if sys.platform=='win32' else 0).stdout

def worker_python(home):
    """Use only the windowless interpreter sealed with this consumer installation."""
    if platform.system()!='Windows':return sys.executable
    recorded=json.loads((home/'install.json').read_text()).get('private_python',{})
    directory=recorded.get('directory','')
    if not directory.startswith('python-') or any(c not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-' for c in directory) or '..' in directory:
        raise ValueError('verified_private_python_required')
    root=home/'support'/directory
    python=root/'python.exe';windowless=root/'pythonw.exe'
    if recorded.get('executable')!='python.exe' or recorded.get('windowless_executable')!='pythonw.exe' or (home/'support').is_symlink() or root.is_symlink() or python.is_symlink() or windowless.is_symlink():
        raise ValueError('verified_windowless_python_required')
    if not python.is_file() or not windowless.is_file() or Path(sys.executable).resolve()!=python.resolve():
        raise ValueError('use_installed_private_python')
    expected=recorded.get('windowless_sha256','')
    if len(expected)!=64 or any(c not in '0123456789abcdef' for c in expected) or hashlib.sha256(windowless.read_bytes()).hexdigest()!=expected:
        raise ValueError('windowless_python_digest_mismatch')
    return str(windowless)


def load_worker(worker):
    spec=importlib.util.spec_from_file_location('update_worker',worker)
    value=importlib.util.module_from_spec(spec);spec.loader.exec_module(value)
    return value

def publish_helper(path,content,mode=0o600):
    """Publish one complete helper; an interrupted copy is never executable."""
    path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    temporary=None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as output:
            temporary=Path(output.name)
            output.write(content);output.flush();os.fsync(output.fileno())
        temporary.chmod(mode);os.replace(temporary,path)
    finally:
        if temporary is not None:temporary.unlink(missing_ok=True)

@contextlib.contextmanager
def enrollment_owner(w,state,timeout=30):
    """Keep admission closed from idle inspection through manager restart."""
    deadline=time.monotonic()+timeout
    with contextlib.ExitStack() as ownership:
        worker_ownership=contextlib.ExitStack()
        def acquire(factory,stack=ownership):
            while True:
                try:return stack.enter_context(factory(state))
                except w.LockBusy:
                    if time.monotonic()>=deadline:raise ValueError('update_helper_busy_before_enrollment')
                    time.sleep(.05)
        acquire(w.enrollment_guard)
        ownership.enter_context(worker_ownership)
        # A cooperating idle helper yields at a whole-cycle boundary. Never
        # read its journal or stop an old/noncooperating helper based on a
        # stale observation. Only singleton ownership makes that read safe.
        acquire(w.single_worker,worker_ownership)
        status=w.read(state/'state.json') if (state/'state.json').exists() else {}
        if not w.enrollment_idle(status,state):raise ValueError('Wait for the current update or connection before changing enrollment')
        yield worker_ownership.close

def enroll(home,state,connector_homes,worker,container_manifest=None,container_image=None,pull_container_image=False,incus_config=None):
    if incus_config and (platform.system()!='Linux' or connector_homes or container_manifest or container_image or pull_container_image):raise ValueError('incus_requires_linux_host_and_separate_participants')
    if incus_config and not home.is_absolute():raise ValueError('absolute_home_required')
    home=Path(os.path.normpath(home)) if incus_config else home.resolve();state=state.resolve()
    if state.is_relative_to(home):raise ValueError('Place the helper outside the agent directory')
    w=load_worker(worker)
    if not hasattr(w,'enrollment_guard'):raise ValueError('worker_does_not_support_serialized_enrollment')
    with enrollment_owner(w,state,timeout=ENROLLMENT_TIMEOUT) as release_singleton:
        return enroll_owned(home,state,connector_homes,worker,w,release_singleton,container_manifest,container_image,pull_container_image,incus_config)

def enroll_owned(home,state,connector_homes,worker,w,release_singleton,container_manifest=None,container_image=None,pull_container_image=False,incus_config=None):
    manager_python=worker_python(home)
    remote=w.read(incus_config) if incus_config else None
    if remote:
        if remote['home']!=str(home) or Path(remote['state']).resolve()!=state/'incus':raise ValueError('incus_enrollment_paths_mismatch')
        spec=importlib.util.spec_from_file_location('incus_provider',worker.parent/'incus_provider.py')
        provider=importlib.util.module_from_spec(spec);spec.loader.exec_module(provider)
        observed=provider.Provider(incus_config).probe()
        if observed['instance_id']!=remote['instance_id']:raise ValueError('instance_identity_mismatch')
        config={'instance_id':remote['instance_id']}
    else:config=json.loads((home/'config.json').read_text())['config']
    identifier=str(uuid.UUID(config['instance_id']))
    existing_path=state/'registration.json'
    previous=w.load_registration(existing_path) if existing_path.exists() else None
    same_home=not previous or (previous['home']==str(home) if remote else Path(previous['home']).resolve()==home)
    if previous and (previous['instance_id']!=identifier or not same_home or bool(previous.get('management'))!=bool(remote)):raise ValueError('Helper directory belongs to a different installation')
    status=w.read(state/'state.json') if (state/'state.json').exists() else {'state':'idle','components':[],'last_check':0}
    if not w.enrollment_idle(status,state):raise ValueError('Wait for the current update or connection before changing enrollment')
    configurations={}
    connector_homes=list(dict.fromkeys([Path(h) for h in (previous or {}).get('slack_homes',[])]+[h.resolve() for h in connector_homes]))
    services=[];components=[];system=platform.system()
    if remote:
        provider_config=state/'incus.json';configurations[provider_config]=remote
        def command(action):return [sys.executable,'-I','-X','utf8',str(state/'incus_provider.py'),'--config',str(provider_config),'--action',action]
        components.append({'id':'instance','provider':'command','protocol':2,'commands':{a:command(a) for a in ('status','plan','apply','rollback','verify')},'restart_scope':{'services':[],'instance':True,'slack_homes':[]}})
    else:
        def service(folder,kind,id):
            if system=='Linux':return {'kind':'systemd-user','name':kind+'-'+id+'.service'}
            info=json.loads((folder/'install.json').read_text());return info['service']
        services.append(service(home,'agent-instance',identifier))
        components.append({'id':'instance','kind':'instance','binary':str(home/'bin'/('agent-instance.exe' if system=='Windows' else 'agent-instance'))})
        backend=(config.get('backend') or {}).get('command','').replace('${AGENT_HOME}',str(home))
        if backend and Path(backend).name in ('agent-runtime','agent-runtime.exe'):
            if not Path(backend).resolve().is_relative_to(home):raise ValueError('Runtime must belong to this installation')
            components.append({'id':'runtime','kind':'runtime','binary':backend})
        for n,folder in enumerate(connector_homes):
            folder=folder.resolve();adapter=json.loads((folder/'adapter.json').read_text())
            services.append(service(folder,'acp-slack-adapter',str(uuid.UUID(adapter['id']))))
            components.append({'id':'slack-'+str(n+1),'kind':'slack','binary':str(folder/'bin/acp-slack-adapter'),'service_name':services[-1]['name']})
        # Enroll supported upstream engines by their actual installed layout. No
        # custom engine command is guessed, replaced, or converted to a native one.
        command=Path(backend) if backend else None
        engine_kind=None;runtime_root=None
        if command:
            candidates=[('codex',home/'backend/runtime'),('claude',home/'engine/releases'),('amplifier-agent',home/'engine/releases')]
            for kind,root in candidates:
                if not command.is_relative_to(root):continue
                folder=command.relative_to(root).parts[0]
                if (kind=='codex' and (root/folder/'runtime.json').is_file()) or (kind=='claude' and command.name in ('claude-agent-acp','claude-agent-acp.exe')) or (kind=='amplifier-agent' and command.name in ('amplifier-agent-acp','amplifier-agent-acp.exe')):
                    engine_kind=kind;runtime_root=root;break
        if engine_kind:
            provider_config=state/'engine.json'
            settings={'kind':engine_kind,'home':str(home),'state':str(state/'engine'),'runtime_root':str(runtime_root),'python':sys.executable,'plans_directory':str(state/'plans')}
            if engine_kind=='amplifier-agent':
                settings['uv']=shutil.which('uv')
                if not settings['uv']:raise ValueError('Install uv on this host to track Amplifier Agent updates')
            configurations[provider_config]=settings
            components.append({'id':'engine','provider':'command','protocol':2,'commands':{a:[sys.executable,'-I','-X','utf8',str(state/'engine_provider.py'),'--config',str(provider_config),'--action',a] for a in ('status','plan','apply','rollback','verify')}})
        if container_manifest:
            manifest=w.read(container_manifest)
            if not any(Path(entry['home']).resolve()==home for entry in manifest['homes']):raise ValueError('Container does not own this installation')
            provider_config=state/'container-image.json'
            configurations[provider_config]={'manifest':str(container_manifest.resolve()),'state':str(state/'container-image'),'installer':str(state/'container/install.py'),'image':container_image or manifest['image'],'pull':pull_container_image}
            components.append({'id':'container-image','provider':'command','protocol':2,'commands':{a:[sys.executable,'-I','-X','utf8',str(state/'container_provider.py'),'--config',str(provider_config),'--action',a] for a in ('status','plan','apply','rollback','verify')}})
    if previous:
        known={p['id'] for p in components}
        components.extend(p for p in previous['components'] if p['id'] not in known and p['id'] not in ('instance','runtime') and not (p['id'].startswith('slack-') and p.get('kind')=='slack'))
        service_names={s['name'] for s in services}
        services.extend(s for s in previous['services'] if s['name'] not in service_names)
    registration={'schema':1,'instance_id':identifier,'home':str(home),'state':str(state),'components':components,'services':services,'slack_homes':[str(h.resolve()) for h in connector_homes]}
    registration['participants']=(previous or {}).get('participants',[])
    if remote:
        registration['management']={'protocol':1,'command':command('management')}
        by_id={p['id']:p for p in registration['participants']}
        for participant in remote.get('participants',[]):
            if participant['id'] in by_id and by_id[participant['id']]!=participant:raise ValueError('existing_participant_changed')
            by_id[participant['id']]=participant
        registration['participants']=list(by_id.values())
    if (previous or {}).get('service_connections') is not None:registration['service_connections']=previous['service_connections']
    if previous and 'when_idle_components' in previous:
        if getattr(w,'WHEN_IDLE_COMPONENTS_VERSION',0) < 1:
            raise ValueError('Update helper cannot preserve component-specific idle installs')
        selected = previous['when_idle_components']
        if not set(selected).issubset(p['id'] for p in components):
            raise ValueError('Update the idle component selection before removing an enrolled component')
        registration['when_idle_components'] = selected
    target=state/'worker.py'
    helpers={Path('worker.py'):worker.read_bytes()}
    for name in ('engine_provider.py','container_provider.py','incus_provider.py','provision-backend.py'):
        source=worker.parent/name
        if source.is_file():helpers[Path(name)]=source.read_bytes()
    if (worker.parent/'container').is_dir():
        for source in sorted((worker.parent/'container').rglob('*')):
            if source.is_file():helpers[source.relative_to(worker.parent)]=source.read_bytes()
    fingerprint=hashlib.sha256(json.dumps({'registration':registration,
        'configurations':{str(p):v for p,v in configurations.items()},
        'helpers':{str(p):hashlib.sha256(v).hexdigest() for p,v in helpers.items()},
        'platform':system,'python':sys.executable,'owner':config.get('owner'),
        'launchd_path':os.environ.get('PATH',os.defpath) if system=='Darwin' else None},sort_keys=True,separators=(',',':')).encode()).hexdigest()
    pending=status.get('enrollment')
    if pending and (not isinstance(pending,dict) or pending.get('schema')!=1 or pending.get('fingerprint')!=fingerprint):raise ValueError('unfinished_enrollment_inputs_changed')
    if not pending:
        # Compatible worker first: before the marker, old registration/support
        # still form the complete original installation. After the marker,
        # every newly launched worker refuses new admission until publication
        # finishes. Existing journal fields, including unknowns, stay intact.
        publish_helper(target,helpers[Path('worker.py')],0o700)
        pending={'schema':1,'fingerprint':fingerprint,'registration_changed':previous!=registration,'enrolled_at':int(w.time.time()*1000)}
        status['enrollment']=pending;w.write(state/'state.json',status)
    for relative,content in helpers.items():
        if relative!=Path('worker.py'):publish_helper(state/relative,content)
    for path,value in configurations.items():w.write(path,value)
    for p in connector_homes:
        (p/'updates').mkdir(exist_ok=True,mode=0o700);(p/'updates/admission.lock').touch(exist_ok=True)
    path=state/'registration.json';w.write(path,registration);w.load_registration(path)
    # Every possible new invocation now runs the complete marker-aware helper.
    # Release the old singleton before asking its OS manager to start again;
    # admission remains held, so a successor cannot read state or start work.
    # Keep the marker through manager publication/dispatch, including unknown
    # outcomes. Only a successful sequence makes final journal publication safe.
    release_singleton()
    name='constellation-updates-'+identifier
    argv=[manager_python,'-I','-X','utf8',str(target),'--registration',str(path)]
    if system=='Linux':
        def quote(x):return '"'+x.replace('\\','\\\\').replace('"','\\"').replace('%','%%').replace('$','$$')+'"'
        unit=Path.home()/'.config/systemd/user'/(name+'.service');unit.parent.mkdir(parents=True,exist_ok=True)
        unit.write_text('[Unit]\nDescription=Updates for one Constellation installation\nAfter=network-online.target\n[Service]\nExecStart='+' '.join(map(quote,argv))+'\nRestart=on-failure\nRestartForceExitStatus=SIGTERM\nRestartSec=5\nUMask=0077\n[Install]\nWantedBy=default.target\n');unit.chmod(0o600)
        active=subprocess.run(['systemctl','--user','is-active','--quiet',name+'.service'],capture_output=True).returncode==0
        run('systemctl','--user','daemon-reload');run('systemctl','--user','enable','--now',name+'.service')
        if active:run('systemctl','--user','restart',name+'.service')
    elif system=='Darwin':
        label='io.'+name;domain='gui/'+str(os.getuid());path=Path.home()/'Library/LaunchAgents'/(label+'.plist');path.parent.mkdir(parents=True,exist_ok=True)
        w.stop_launchd(domain+'/'+label)
        # launchd does not inherit the installer shell's PATH. Preserve the
        # owner's tool lookup so Homebrew gh remains available for release API
        # rate-limit fallback and authenticated development-build downloads.
        path.write_bytes(plistlib.dumps({'Label':label,'ProgramArguments':argv,'EnvironmentVariables':{'PATH':os.environ.get('PATH',os.defpath)},'RunAtLoad':True,'KeepAlive':True,'ThrottleInterval':5,'StandardOutPath':str(state/'stdout.log'),'StandardErrorPath':str(state/'stderr.log')}));path.chmod(0o600)
        run('launchctl','bootstrap',domain,str(path))
    elif system=='Windows':
        import base64
        encoded=base64.b64encode(json.dumps([name,manager_python,subprocess.list2cmdline(argv[1:]),config['owner']]).encode()).decode()
        # Like the instance itself, this helper belongs to the logged-in owner.
        # An unrestricted logon trigger needs elevation on ordinary desktops.
        script="$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue'; $d=ConvertFrom-Json ([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('"+encoded+"'))); $action=New-ScheduledTaskAction -Execute $d[1] -Argument $d[2]; $trigger=New-ScheduledTaskTrigger -AtLogOn -User $d[3]; $principal=New-ScheduledTaskPrincipal -UserId $d[3] -LogonType Interactive -RunLevel Limited; $settings=New-ScheduledTaskSettingsSet -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries; Register-ScheduledTask -TaskName $d[0] -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null; Start-ScheduledTask -TaskName $d[0]"
        run('powershell.exe','-NoProfile','-NonInteractive','-EncodedCommand',base64.b64encode(script.encode('utf-16-le')).decode())
    else:raise ValueError('Unsupported platform')
    if pending['registration_changed']:
        status.update(enrolled_at=pending['enrolled_at'],state='idle',last_check=0,plan_id=None,rollback_plan_id=None)
    status.pop('enrollment',None);w.write(state/'state.json',status)
    return {'installed':True,'registration':str(state/'registration.json'),'service':name}

if __name__=='__main__':
    os.umask(0o077);p=argparse.ArgumentParser(description=__doc__);p.add_argument('--home',required=True,type=Path);p.add_argument('--state',type=Path);p.add_argument('--slack-home',type=Path,action='append',default=[]);p.add_argument('--container-manifest',type=Path);p.add_argument('--container-image');p.add_argument('--pull-container-image',action='store_true');p.add_argument('--worker',type=Path,default=Path(__file__).with_name('worker.py'));p.add_argument('--incus-config',type=Path);a=p.parse_args()
    identity=json.loads(a.incus_config.read_text())['instance_id'] if a.incus_config else json.loads((a.home/'config.json').read_text())['config']['instance_id']
    root=a.state or Path.home()/'.local/share/constellation-updates'/identity
    print(json.dumps(enroll(a.home,root,a.slack_home,a.worker,a.container_manifest,a.container_image,a.pull_container_image,a.incus_config)))
