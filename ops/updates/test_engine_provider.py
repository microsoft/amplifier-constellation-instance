import importlib.util,json,os,sys,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
spec=importlib.util.spec_from_file_location('engine',Path(__file__).with_name('engine_provider.py'));e=importlib.util.module_from_spec(spec);spec.loader.exec_module(e)
class EngineTests(unittest.TestCase):
 def setUp(self):
  t=tempfile.TemporaryDirectory();self.addCleanup(t.cleanup);self.root=Path(t.name);self.home=self.root/'agent';self.runtime=self.home/'engine/releases';self.old=self.runtime/'claude-agent-acp-1.0.0';self.old.mkdir(parents=True)
  (self.old/'claude-agent-acp').write_text('old');(self.old/'claude').write_text('old companion')
  self.backend={'command':str(self.old/'claude-agent-acp'),'args':[],'env':{'KEEP':'same'},'secret_env':{'KEY':'owned'},'working_directory':'${AGENT_HOME}/workspace'}
  e.w.write(self.home/'config.json',{'revision':7,'config':{'backend':self.backend,'identity':'keep'}})
  c=self.root/'provider.json';e.w.write(c,{'home':str(self.home),'runtime_root':str(self.runtime),'state':str(self.root/'owner'),'kind':'claude'});self.p=e.Provider(c)
 def planned(self):
  def stage(release,dest):
   (dest/'claude-agent-acp').write_text('new');(dest/'claude').write_text('new companion');return str(dest/'claude-agent-acp')
  with patch.object(self.p,'discover',return_value={'version':'1.1.0'}),patch.object(self.p,'stage',side_effect=stage):p=self.p.plan()
  file=self.root/'plan.json';e.w.write(file,{'id':'12345678-1234-1234-1234-123456789012','plan':p});env=patch.dict(os.environ,CONSTELLATION_UPDATE_PLAN=str(file));env.start();self.addCleanup(env.stop);return p
 def test_staged_apply_and_rollback_preserve_engine_settings_and_history(self):
  (self.home/'history').write_text('conversation');p=self.planned();self.assertEqual(e.w.read(self.home/'config.json')['revision'],7)
  self.p.apply();cfg=e.w.read(self.home/'config.json');self.assertEqual(cfg['revision'],8);self.assertEqual(cfg['config']['backend']['env'],self.backend['env']);self.assertEqual(cfg['config']['backend']['secret_env'],self.backend['secret_env'])
  self.assertEqual(self.p.status()['version'],'1.1.0');self.p.apply();self.assertEqual(e.w.read(self.home/'config.json')['revision'],8)
  self.p.rollback();self.assertEqual(e.w.read(self.home/'config.json')['config']['backend'],self.backend);self.assertEqual((self.home/'history').read_text(),'conversation')
 def test_tampered_candidate_refused_before_binding_switch(self):
  p=self.planned();(Path(p['candidate'])/'claude').write_text('tampered')
  with self.assertRaisesRegex(ValueError,'staged_engine_changed'):self.p.apply()
  self.assertEqual(e.w.read(self.home/'config.json')['revision'],7)
 def test_concurrent_backend_change_not_overwritten(self):
  self.planned();cfg=e.w.read(self.home/'config.json');cfg['config']['backend']['env']['KEEP']='new choice';e.w.write(self.home/'config.json',cfg)
  with self.assertRaisesRegex(ValueError,'backend_changed'):self.p.apply()
 def test_different_identity_configuration_survives_cutover(self):
  self.planned();cfg=e.w.read(self.home/'config.json');cfg['config']['identity']='edited';cfg['revision']=8;e.w.write(self.home/'config.json',cfg);self.p.apply()
  self.assertEqual(e.w.read(self.home/'config.json')['config']['identity'],'edited');self.assertEqual(e.w.read(self.home/'config.json')['revision'],9)
 def test_failed_staging_cleans_only_its_candidate(self):
  with patch.object(self.p,'discover',return_value={'version':'1.1.0'}),patch.object(self.p,'stage',side_effect=ValueError('failed')):
   with self.assertRaises(ValueError):self.p.plan()
  self.assertEqual(list(self.runtime.iterdir()),[self.old])
 def test_no_update_does_not_install_or_mutate(self):
  with patch.object(self.p,'discover',return_value=None),patch.object(self.p,'stage') as stage:
   self.assertFalse(self.p.plan()['available']);stage.assert_not_called()
 def test_missing_platform_release_preserves_engine_and_reports_unavailable(self):
  before=(self.home/'config.json').read_bytes()
  for assets in ([],[{'name':'claude-agent-acp-windows-x64.zip'}]):
   release={'tag_name':'v1.1.0','html_url':'https://github.com/agentclientprotocol/claude-agent-acp/releases/tag/v1.1.0','assets':assets}
   with self.subTest(assets=assets),patch.object(e.w,'gh',return_value=release),patch.object(e.platform,'system',return_value='Linux'),patch.object(e.platform,'machine',return_value='aarch64'),patch.object(self.p,'stage') as stage:
    result=self.p.plan()
    self.assertEqual(result,{'available':False,'version':'1.0.0','release_version':'1.1.0','reason':'release_not_available_for_platform'})
    stage.assert_not_called();self.assertEqual(list(self.runtime.iterdir()),[self.old]);self.assertEqual((self.home/'config.json').read_bytes(),before)
 def test_platform_release_becomes_available_on_later_check(self):
  release={'tag_name':'v1.1.0','html_url':'https://github.com/agentclientprotocol/claude-agent-acp/releases/tag/v1.1.0','assets':[]}
  asset={'name':'claude-agent-acp-linux-arm64.tar.gz','digest':'sha256:'+'a'*64}
  def stage(release,dest):
   self.assertEqual(release['asset'],asset);(dest/'claude-agent-acp').write_text('new');return str(dest/'claude-agent-acp')
  with patch.object(e.w,'gh',side_effect=[release,{**release,'assets':[asset]}]),patch.object(e.platform,'system',return_value='Linux'),patch.object(e.platform,'machine',return_value='aarch64'),patch.object(self.p,'stage',side_effect=stage) as install:
   self.assertFalse(self.p.plan()['available']);self.assertTrue(self.p.plan()['available']);install.assert_called_once()
  self.assertEqual(e.w.read(self.home/'config.json')['revision'],7)
 def test_release_metadata_failure_remains_an_error(self):
  with patch.object(e.w,'gh',side_effect=RuntimeError('metadata unavailable')),patch.object(self.p,'stage') as stage:
   with self.assertRaisesRegex(RuntimeError,'metadata unavailable'):self.p.plan()
   stage.assert_not_called()
 def test_worker_still_plans_independent_source_when_engine_asset_is_absent(self):
  components=[]
  for name in ['engine','minecraft']:
   components.append({'id':name,'provider':'command','protocol':2,'commands':{action:[sys.executable,name,action] for action in ['status','plan','apply','verify','rollback']},'restart_scope':{'services':[],'instance':False,'slack_homes':[]}})
  registration=self.root/'registration.json';e.w.write(registration,{'schema':1,'instance_id':'fixture','home':str(self.home),'state':str(self.root/'shared'),'components':components,'services':[]})
  with patch.object(e.w.ssl,'create_default_context'):worker=e.w.Worker(registration)
  worker.report=lambda *args,**kwargs:None
  calls=[]
  def run(argv,**kwargs):
   _,component,action=argv;calls.append((component,action))
   result=getattr(self.p,action)() if component=='engine' else ({'version':'old-source'} if action=='status' else {'available':True,'version':'new-source'})
   return json.dumps(result).encode()
  release={'tag_name':'v1.1.0','html_url':'https://github.com/agentclientprotocol/claude-agent-acp/releases/tag/v1.1.0','assets':[]}
  with patch.object(e.w,'run',side_effect=run),patch.object(e.w,'gh',return_value=release),patch.object(self.p,'stage') as stage:
   plan=worker.build_plan({'revision':0,'channel':'stable'})
  self.assertEqual(calls,[('engine','status'),('engine','plan'),('minecraft','status'),('minecraft','plan')]);stage.assert_not_called()
  self.assertEqual([(p['id'],p['available']) for p in plan['components']],[('engine',False),('minecraft',True)])
  frozen=e.w.read(worker.root/'plans'/plan['id']/'engine.provider.json')['plan']
  self.assertEqual(frozen['reason'],'release_not_available_for_platform');self.assertEqual(self.p.status()['version'],'1.0.0')
 def test_declared_family_cannot_switch(self):
  self.planned();self.p.apply();current=self.p.current()[2];record=e.w.read(current/'engine-update.json');record['kind']='codex';e.w.write(current/'engine-update.json',record)
  with self.assertRaisesRegex(ValueError,'family_changed'):self.p.current()
 def test_bytecode_cache_is_not_engine_drift(self):
  p=self.planned();folder=Path(p['candidate']);(folder/'__pycache__').mkdir();(folder/'__pycache__/loaded.pyc').write_bytes(b'transient');self.p.apply();self.assertTrue(self.p.verify()['healthy'])
 def test_windows_executable_paths_keep_placeholder_and_account_paths(self):
  value={'command':'C:/agent/releases/old/bin/engine.exe','env':{'ACCOUNT':'C:/agent/account'}}
  result=e.remap(value,r'C:\agent\releases\old',r'C:\agent\releases\new')
  self.assertEqual(result['command'],'C:/agent/releases/new/bin/engine.exe');self.assertEqual(result['env'],value['env'])
 def test_release_binary_limit_is_explicit(self):
  import io,tarfile
  out=io.BytesIO()
  with tarfile.open(fileobj=out,mode='w:gz') as archive:
   member=tarfile.TarInfo('claude');member.size=6;archive.addfile(member,io.BytesIO(b'123456'))
  with self.assertRaises(ValueError):e.w.extract(out.getvalue(),'claude',limit=5)
  self.assertEqual(e.w.extract(out.getvalue(),'claude',limit=6),b'123456')

class CodexEngineTests(unittest.TestCase):
 def setUp(self):
  import hashlib
  t=tempfile.TemporaryDirectory();self.addCleanup(t.cleanup);self.root=Path(t.name)
  self.home=self.root/'agent';self.runtime=self.home/'backend/runtime'
  self.suffix='.exe' if os.name=='nt' else ''
  self.provision=e.module('provision_engine_test',Path(__file__).resolve().parents[2]/'scripts/provision-backend.py')
  self.bundle='codex-0.165.0-acp-2.5.0-node-22.23.2'
  self.old=self.runtime/self.bundle
  self._populate_bundle(self.old,self.bundle,'0.165.0','2.5.0','22.23.2')
  self.backend={'command':'${AGENT_HOME}/backend/runtime/'+self.bundle+'/node/bin/node'+self.suffix,'args':['${AGENT_HOME}/backend/runtime/'+self.bundle+'/acp/dist/index.js'],'env':{'CODEX_PATH':'${AGENT_HOME}/backend/runtime/'+self.bundle+'/codex/bin/codex'+self.suffix},'secret_env':{},'working_directory':'${AGENT_HOME}/workspace'}
  e.w.write(self.home/'config.json',{'revision':3,'config':{'backend':self.backend}})
  c=self.root/'provider.json';e.w.write(c,{'home':str(self.home),'runtime_root':str(self.runtime),'state':str(self.root/'owner'),'kind':'codex'});self.p=e.Provider(c)

 def _populate_bundle(self,folder,bundle,cv,av,nv):
  import hashlib
  files={
   'node/bin/node'+self.suffix:b'node-'+nv.encode(),
   'codex/bin/codex'+self.suffix:b'codex-'+cv.encode(),
   'codex/bin/codex-code-mode-host'+self.suffix:b'host-'+cv.encode(),
   'acp/dist/index.js':b'acp-'+av.encode(),
  }
  sha={}
  for rel,data in files.items():
   path=folder/rel;path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(data)
   sha[str(path.relative_to(folder))]=hashlib.sha256(data).hexdigest()
  e.w.write(folder/'runtime.json',{'schema_version':1,'bundle':bundle,'codex_version':cv,'acp_version':av,'node_version':nv,'sha256':sha})

 def _mock_upstream(self,cv,av,nv):
  import io
  key=self.provision.platform_key()
  node_name='node-v'+nv+'-'+key.replace('win32','win')+('.zip' if os.name=='nt' else '.tar.gz')
  def fake_http_json(url):
   if url.endswith('@openai%2Fcodex/latest'):return {'version':cv}
   if url.endswith('@agentclientprotocol%2Fcodex-acp/latest'):return {'version':av,'dist':{'tarball':'https://registry.npmjs.org/acp.tgz','integrity':'sha512-abc'}}
   if url.endswith('index.json'):return [{'version':'v'+nv,'lts':'Jod'}]
   if '/@openai%2Fcodex/' in url:return {'dist':{'tarball':'https://registry.npmjs.org/codex.tgz','integrity':'sha512-def'}}
   raise AssertionError('unexpected url: '+url)
  def fake_urlopen(url,timeout=30):
   return io.BytesIO((('a'*64)+'  '+node_name+'\n').encode())
  return fake_http_json,fake_urlopen

 def _stage_release(self,release,destination):
  lock=release['lock']
  self._populate_bundle(destination,lock['bundle'],lock['codex_version'],lock['acp_version'],lock['node_version'])
  return str(destination/'node/bin'/('node.exe' if os.name=='nt' else 'node'))

 def test_codex_update_and_rollback_succeed_when_node_was_removed_before_plan(self):
  (self.old/('node/bin/node'+self.suffix)).unlink()
  fake_http_json,fake_urlopen=self._mock_upstream('0.165.0','2.5.0','22.24.0')
  with patch.object(e,'module',return_value=self.provision),patch.object(e.w,'http_json',side_effect=fake_http_json),patch.object(e.urllib.request,'urlopen',side_effect=fake_urlopen),patch.object(self.p,'stage',side_effect=self._stage_release):
   plan=self.p.plan()
  self.assertTrue(plan['available'])
  self.assertEqual(plan['version'],'codex-0.165.0-acp-2.5.0-node-22.24.0')
  plan_file=self.root/'plan.json';e.w.write(plan_file,{'id':'12345678-1234-1234-1234-123456789012','plan':plan})
  with patch.dict(os.environ,CONSTELLATION_UPDATE_PLAN=str(plan_file)):
   self.assertTrue(self.p.apply()['healthy'])
   self.assertTrue((Path(plan['candidate'])/('node/bin/node'+self.suffix)).is_file())
   self.assertEqual(self.p.status()['version'],'codex-0.165.0-acp-2.5.0-node-22.24.0')
   self.assertTrue(self.p.rollback()['healthy'])
   self.assertEqual(e.w.read(self.home/'config.json')['config']['backend'],self.backend)

 def test_codex_same_version_repairs_missing_node_only_and_refuses_tampered_bundle(self):
  (self.old/('node/bin/node'+self.suffix)).unlink()
  fake_http_json,fake_urlopen=self._mock_upstream('0.165.0','2.5.0','22.23.2')
  # A stray engine-update.json in a non-update-codex-* directory must be rejected.
  stray_marker=self.old/'engine-update.json'
  e.w.write(stray_marker,{'kind':'codex','version':self.bundle})
  with patch.object(e,'module',return_value=self.provision),patch.object(e.w,'http_json',side_effect=fake_http_json),patch.object(e.urllib.request,'urlopen',side_effect=fake_urlopen),patch.object(self.p,'stage') as stage:
   self.assertFalse(self.p.plan()['available'])
   stage.assert_not_called()
  stray_marker.unlink()

  # Clean ordinary bundle with missing Node repairs and switches into a real update-codex-* directory.
  with patch.object(e,'module',return_value=self.provision),patch.object(e.w,'http_json',side_effect=fake_http_json),patch.object(e.urllib.request,'urlopen',side_effect=fake_urlopen),patch.object(self.p,'stage',side_effect=self._stage_release):
   plan=self.p.plan()
  self.assertTrue(plan['available'])
  self.assertEqual(plan['version'],self.bundle)
  plan_file=self.root/'plan-repair.json';e.w.write(plan_file,{'id':'12345678-1234-1234-1234-123456789013','plan':plan})
  with patch.dict(os.environ,CONSTELLATION_UPDATE_PLAN=str(plan_file)):
   self.assertTrue(self.p.apply()['healthy'])
  updated_folder=self.p.current()[2]
  self.assertTrue(updated_folder.name.startswith('update-codex-'))
  self.assertTrue((updated_folder/'engine-update.json').is_file())

  # Once repaired, the next check sees no update available.
  with patch.object(e,'module',return_value=self.provision),patch.object(e.w,'http_json',side_effect=fake_http_json),patch.object(e.urllib.request,'urlopen',side_effect=fake_urlopen),patch.object(self.p,'stage') as stage:
   self.assertFalse(self.p.plan()['available'])
   stage.assert_not_called()

  # Removing only Node from the real update-codex-* layout (with valid engine-update.json) repairs cleanly.
  (updated_folder/('node/bin/node'+self.suffix)).unlink()
  with patch.object(e,'module',return_value=self.provision),patch.object(e.w,'http_json',side_effect=fake_http_json),patch.object(e.urllib.request,'urlopen',side_effect=fake_urlopen),patch.object(self.p,'stage',side_effect=self._stage_release):
   plan2=self.p.plan()
  self.assertTrue(plan2['available'])
  self.assertEqual(plan2['version'],self.bundle)
  plan_file2=self.root/'plan-repair-2.json';e.w.write(plan_file2,{'id':'12345678-1234-1234-1234-123456789014','plan':plan2})
  with patch.dict(os.environ,CONSTELLATION_UPDATE_PLAN=str(plan_file2)):
   self.assertTrue(self.p.apply()['healthy'])

  # If a remaining file is tampered with or an unexpected codex/bin file exists, do not trigger silent repair.
  current_folder=self.p.current()[2]
  self.assertTrue(current_folder.name.startswith('update-codex-'))
  (current_folder/('node/bin/node'+self.suffix)).unlink()
  extra_bin=current_folder/'codex/bin/extra'
  extra_bin.write_bytes(b'extra')
  with patch.object(e,'module',return_value=self.provision),patch.object(e.w,'http_json',side_effect=fake_http_json),patch.object(e.urllib.request,'urlopen',side_effect=fake_urlopen),patch.object(self.p,'stage') as stage:
   self.assertFalse(self.p.plan()['available'])
   stage.assert_not_called()
  extra_bin.unlink()

  (current_folder/('codex/bin/codex'+self.suffix)).write_bytes(b'tampered')
  with patch.object(e,'module',return_value=self.provision),patch.object(e.w,'http_json',side_effect=fake_http_json),patch.object(e.urllib.request,'urlopen',side_effect=fake_urlopen),patch.object(self.p,'stage') as stage:
   self.assertFalse(self.p.plan()['available'])
   stage.assert_not_called()

  # Missing bundle key in runtime.json fails closed cleanly instead of raising KeyError.
  manifest=e.w.read(current_folder/'runtime.json')
  manifest.pop('bundle',None)
  e.w.write(current_folder/'runtime.json',manifest)
  with patch.object(e,'module',return_value=self.provision),patch.object(e.w,'http_json',side_effect=fake_http_json),patch.object(e.urllib.request,'urlopen',side_effect=fake_urlopen),patch.object(self.p,'stage') as stage:
   self.assertFalse(self.p.plan()['available'])
   stage.assert_not_called()

if __name__=='__main__':unittest.main()
