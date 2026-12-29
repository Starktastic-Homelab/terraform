"""Run the real orchestration against fake executables and the real durable lock."""
from contextlib import redirect_stdout
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import ssl
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import zipfile
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'scripts'))
import maintenance_apply
from maintenance_apply import execute
from k3s_replace_guard import k3s_replacements, new_master_keeps_workers

def vm(address,actions,type='proxmox_virtual_environment_vm',importing=False,**after):
    # Shape of `terraform show -json` for bpg/proxmox; a planned create carries its clone source (template 901).
    before=None if actions==['create'] else {'name':address,'disk':[{'interface':'virtio0','datastore_id':'vm-pool','size':96}]}
    planned=None if actions==['delete'] else {**(before or {}),**({'clone':[{'vm_id':901,'full':True}]} if 'create' in actions else {}),**after}
    change={'actions':actions,'before':before,'after':planned,'after_unknown':{}}
    if importing:change['importing']={'id':'pve/200'}
    return {'address':address,'type':type,'change':change}

BASE='packer-k3s-debian-13.8.0-1'
VARS={'base_vm_name':{'value':BASE}}
K3S_WORKER='module.worker_nodes[0].proxmox_virtual_environment_vm.vm'
K3S_WORKER1='module.worker_nodes[1].proxmox_virtual_environment_vm.vm'
K3S_MASTER='module.master_nodes[0].proxmox_virtual_environment_vm.vm'
REPLACE=['delete','create']
STORAGE='proxmox_virtual_environment_vm.storage'
CANARY='module.canary.proxmox_virtual_environment_vm.vm'
K3S_REPLACE={'resource_changes':[vm(K3S_WORKER,['delete','create'])],'variables':VARS}
DRAIN=['--ignore-daemonsets','--delete-emptydir-data','--disable-eviction','--timeout=120s']

class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.lock=self.root/'lock';self.lock.mkdir()
        (self.lock/'runner-instance').write_text('runner')
        self.env=patch.dict(os.environ,{'HOMELAB_RUNNER_INSTANCE':'runner','MAINTENANCE_OWNER':'terraform/test/1'})
        self.env.start();self.addCleanup(self.env.stop)
        self.commands=[];self.calls=[];self.fail=None
        self.plan={'resource_changes':[]}
        self.output=self.root/'output'
        self.output_env=patch.dict(os.environ,{'GITHUB_OUTPUT':str(self.output)})
        self.output_env.start();self.addCleanup(self.output_env.stop)
        self.cwd=os.getcwd();os.chdir(self.root);self.addCleanup(os.chdir,self.cwd)
        # Destroy mode reads the k3s template from the checkout and the manifest name from the env (I6).
        (self.root/'terraform.tfvars').write_text('master_count = 1\nk3s_template_vmid = 901\n')
        self.name_env=patch.dict(os.environ,{'TF_VAR_base_vm_name':BASE})
        self.name_env.start();self.addCleanup(self.name_env.stop)
        # No test reaches PVE: every clone check passes unless a test says otherwise.
        clone=patch('maintenance_apply.check_clone_source.main',return_value=0)
        self.clone=clone.start();self.addCleanup(clone.stop)
        # The cluster and the Proxmox VM list the storage delete guard reads: running, two of three nodes schedulable.
        self.nodes=[{'metadata':{'name':'worker','labels':{}}},
                    {'metadata':{'name':'master','labels':{'node-role.kubernetes.io/control-plane':'true'}}},
                    {'metadata':{'name':'held-worker','labels':{}},'spec':{'unschedulable':True}}]
        self.attachments=[]
        self.vms=[{'vmid':200+i,'name':n,'tags':'k3s;x','status':'running'} for i,n in enumerate(['master','worker','held-worker'])]
        get=patch('maintenance_apply.check_clone_source.get',side_effect=lambda path:self.vms)
        self.pve=get.start();self.addCleanup(get.stop)

    def drained(self):
        for node in self.nodes:
            node['spec']={'unschedulable':True};node['status']={'conditions':[{'type':'Ready','status':'True'}]}

    def run_command(self,args,**kwargs):
        self.commands.append(args);self.calls.append((kwargs.get('cwd'),args))
        # Every actual mutation sees the real persisted ownership record.
        self.assertTrue((self.lock/'operation.json').exists())
        if self.fail and self.fail in ' '.join(args):raise subprocess.CalledProcessError(1,args)
        if args[:3]==['terraform','show','-json']:return subprocess.CompletedProcess(args,0,stdout=json.dumps(self.plan))
        items=self.attachments if args[:3]==['kubectl','get','volumeattachments'] else self.nodes
        return subprocess.CompletedProcess(args,0,stdout=json.dumps({'items':items}))

    def test_every_mode_acquires_before_mutation_and_releases_on_success(self):
        for mode in ['normal','drain','destroy']:
            with self.subTest(mode=mode),patch('maintenance_apply.subprocess.run',side_effect=self.run_command):
                self.commands=[];execute(mode,False,self.lock)
                self.assertFalse((self.lock/'operation.json').exists())
                apply=['terraform','apply','-auto-approve' if mode=='destroy' else 'plan.tfplan']
                self.assertIn(apply,self.commands)
                if mode=='destroy':self.assertIn(['terraform','destroy','-auto-approve'],self.commands)
                else:
                    # A dispatch without a PR plan still applies only a plan the gates have read.
                    self.assertLess(self.commands.index(['terraform','plan','-out=plan.tfplan']),self.commands.index(['terraform','show','-json','plan.tfplan']))
                    self.assertLess(self.commands.index(['terraform','show','-json','plan.tfplan']),self.commands.index(apply))
                if mode=='drain':
                    self.assertLess(self.commands.index(['terraform','show','-json','plan.tfplan']),self.commands.index(['kubectl','cordon','worker']))
                    self.assertLess(self.commands.index(['kubectl','cordon','worker']),self.commands.index(apply))
                    self.assertFalse(any(cmd[0]=='kubectl' for cmd in self.commands[self.commands.index(apply)+1:]))
                output=dict(line.split('=',1) for line in self.output.read_text().splitlines())
                self.assertEqual(json.loads(output['drained_nodes']), ['worker','master'] if mode=='drain' else [])

    def test_failed_mutations_keep_lock_and_skip_later_stages(self):
        for fail in ['cordon','drain','terraform init','terraform apply']:
            with self.subTest(fail=fail),patch('maintenance_apply.subprocess.run',side_effect=self.run_command):
                self.fail=fail;self.commands=[]
                with self.assertRaises(subprocess.CalledProcessError):execute('drain',False,self.lock)
                self.assertTrue((self.lock/'operation.json').exists())
                self.assertFalse(self.output.exists())
                count=len(self.commands)
                with self.assertRaises(FileExistsError):execute('normal',False,self.lock)
                self.assertEqual(len(self.commands),count)
                (self.lock/'operation.json').unlink()

    def test_missing_marker_blocks_all_commands(self):
        (self.lock/'runner-instance').unlink()
        with patch('maintenance_apply.subprocess.run',side_effect=self.run_command):
            with self.assertRaises(FileNotFoundError):execute('destroy',False,self.lock)
        self.assertEqual(self.commands,[])

    def test_invalid_or_missing_pr_plan_refused(self):
        for value in [None,'1','bogus']:
            if value is not None:Path('plan.exitcode').write_text(value)
            with self.subTest(value=value),patch('maintenance_apply.subprocess.run',side_effect=self.run_command):
                with self.assertRaises(ValueError):execute('normal',True,self.lock)
                self.assertEqual(self.commands,[])

    def test_saved_plan_used_and_no_changes_skips_mutation(self):
        Path('plan.tfplan').write_bytes(b'fixture');Path('plan.exitcode').write_text('2')
        with patch('maintenance_apply.subprocess.run',side_effect=self.run_command):
            self.assertTrue(execute('normal',True,self.lock))
        self.assertIn(['terraform','apply','plan.tfplan'],self.commands)
        self.commands=[];Path('plan.exitcode').write_text('0')
        with patch('maintenance_apply.subprocess.run',side_effect=self.run_command):
            self.assertFalse(execute('drain',True,self.lock))
        self.assertEqual(self.commands,[])
        output=dict(line.split('=',1) for line in self.output.read_text().splitlines())
        self.assertEqual(output['has_changes'],'false')
        self.assertEqual(json.loads(output['drained_nodes']),[])

    def test_capture_is_explicit(self):
        captured=[]
        def record(args,**kwargs):
            captured.append((tuple(args),kwargs['capture_output']))
            return self.run_command(args,**kwargs)
        with patch('maintenance_apply.subprocess.run',side_effect=record):execute('drain',False,self.lock)
        self.assertEqual({args for args,capture in captured if capture is True},
                         {('kubectl','get','nodes','-o','json'),('terraform','show','-json','plan.tfplan')})
        self.assertTrue(all(capture in (True,False) for _,capture in captured))

    def saved_plan(self):
        Path('plan.tfplan').write_bytes(b'fixture');Path('plan.exitcode').write_text('2')

    def assert_drained_before_apply(self):
        apply=self.commands.index(['terraform','apply','plan.tfplan'])
        for name in ['worker','master']:
            self.assertLess(self.commands.index(['kubectl','cordon',name]),apply)
            self.assertLess(self.commands.index(['kubectl','drain',name,*DRAIN]),apply)
        output=dict(line.split('=',1) for line in self.output.read_text().splitlines())
        self.assertEqual(output['has_changes'],'true')
        self.assertEqual(json.loads(output['drained_nodes']),['worker','master'])
        self.assertFalse((self.lock/'operation.json').exists())

    def test_normal_mode_k3s_replace_drains_first(self):
        self.saved_plan();self.plan=K3S_REPLACE
        out=io.StringIO()
        with redirect_stdout(out),patch('maintenance_apply.subprocess.run',side_effect=self.run_command):execute('normal',True,self.lock)
        self.assertIn('::notice::k3s VM replace: draining first (D41): '+K3S_WORKER,out.getvalue())
        self.assert_drained_before_apply()

    def test_dispatch_k3s_replace_drains_first(self):
        self.plan=K3S_REPLACE
        with patch('maintenance_apply.subprocess.run',side_effect=self.run_command):execute('normal',False,self.lock)
        self.assertLess(self.commands.index(['terraform','plan','-out=plan.tfplan']),self.commands.index(['kubectl','cordon','worker']))
        self.assert_drained_before_apply()

    def test_normal_mode_without_k3s_replace_does_not_drain(self):
        self.saved_plan();self.plan={'resource_changes':[vm(K3S_WORKER,['update'])]}
        with patch('maintenance_apply.subprocess.run',side_effect=self.run_command):execute('normal',True,self.lock)
        self.assertFalse(any(cmd[0]=='kubectl' for cmd in self.commands))
        self.assertIn(['terraform','apply','plan.tfplan'],self.commands)
        output=dict(line.split('=',1) for line in self.output.read_text().splitlines())
        self.assertEqual(json.loads(output['drained_nodes']),[])

    def test_chdir_never_drains(self):
        # A storage-shaped plan (its clone inputs present), so only the drain switch is under test.
        self.storage_plan();self.drained();self.plan=self.storage_vm(['create'])
        self.plan['resource_changes']=[vm(K3S_WORKER,['delete','create'],disk=[{'interface':'virtio0','datastore_id':'local-zfs','size':4}])]
        with patch('maintenance_apply.subprocess.run',side_effect=self.run_command):execute('normal',True,self.lock,workdir='storage')
        self.assertFalse(any(cmd[:2] in (['kubectl','cordon'],['kubectl','drain']) for cmd in self.commands))
        self.assertIn(('storage',['terraform','apply','plan.tfplan']),self.calls)

    def test_k3s_replace_with_api_down_keeps_the_lock(self):
        self.saved_plan();self.plan=K3S_REPLACE;self.fail='kubectl get nodes'
        with patch('maintenance_apply.subprocess.run',side_effect=self.run_command):
            with self.assertRaises(subprocess.CalledProcessError):execute('normal',True,self.lock)
        self.assertFalse(any(cmd[:2]==['terraform','apply'] for cmd in self.commands))
        self.assertTrue((self.lock/'operation.json').exists())
        self.assertFalse(self.output.exists())

    def test_destroy_mode_skips_the_replace_switch(self):
        self.plan=K3S_REPLACE
        with patch('maintenance_apply.subprocess.run',side_effect=self.run_command):execute('destroy',False,self.lock)
        self.assertNotIn(['terraform','show','-json','plan.tfplan'],self.commands)
        self.assertFalse(any(cmd[0]=='kubectl' for cmd in self.commands))

    def storage_plan(self,code='2'):
        Path('storage').mkdir(exist_ok=True)
        Path('storage/plan.tfplan').write_bytes(b'fixture');Path('storage/plan.exitcode').write_text(code)

    def test_chdir_runs_in_the_root_and_never_dispatches(self):
        self.storage_plan()
        with patch('maintenance_apply.subprocess.run',side_effect=self.run_command):
            self.assertTrue(execute('normal',True,self.lock,workdir='storage'))
        self.assertTrue(all(cwd=='storage' for cwd,a in self.calls if a[0]=='terraform'))
        self.assertIn(('storage',['terraform','apply','plan.tfplan']),self.calls)
        out=dict(l.split('=',1) for l in self.output.read_text().splitlines())
        self.assertEqual(out,{'changed':'true'})  # no has_changes, no drained_nodes
        self.assertFalse((self.lock/'operation.json').exists())

    def test_chdir_refuses_other_modes_before_lock(self):
        self.storage_plan()
        for mode,saved in [('drain',True),('destroy',True),('normal',False)]:
            with self.subTest(mode=mode,saved=saved),patch('maintenance_apply.subprocess.run',side_effect=self.run_command):
                with self.assertRaises(ValueError):execute(mode,saved,self.lock,workdir='storage')
                self.assertEqual(self.commands,[])
                self.assertFalse((self.lock/'operation.json').exists())

    def test_chdir_reads_its_own_plan_files(self):
        Path('plan.tfplan').write_bytes(b'fixture');Path('plan.exitcode').write_text('2')
        Path('storage').mkdir();Path('storage/plan.tfplan').write_bytes(b'fixture')
        with patch('maintenance_apply.subprocess.run',side_effect=self.run_command):
            with self.assertRaisesRegex(ValueError,'PR plan or its successful exit status is missing'):
                execute('normal',True,self.lock,workdir='storage')
        self.assertEqual(self.commands,[])

    def storage_vm(self,actions):
        return {'resource_changes':[{'address':'proxmox_virtual_environment_vm.storage','type':'proxmox_virtual_environment_vm',
                                     'change':{'actions':actions,'before':None,'after':{'disk':[
                                         {'interface':'virtio1','datastore_id':'k3s-block','size':64},
                                         {'interface':'virtio0','datastore_id':'local-zfs','size':4}]}}}],
                'variables':{'storage_template_vmid':{'value':902},'storage_template_name':{'value':'packer-storage-13.7.0-1'}}}

    def test_clone_check_runs_only_for_a_create(self):
        self.storage_plan();self.drained()
        for actions,called in [(['delete','create'],True),(['create'],True),(['update'],False),(['no-op'],False)]:
            self.plan=self.storage_vm(actions)
            with self.subTest(actions=actions),patch('maintenance_apply.subprocess.run',side_effect=self.run_command),\
                    patch('maintenance_apply.check_clone_source.main',return_value=0) as main:
                execute('normal',True,self.lock,workdir='storage')
                if called:main.assert_called_once_with(902,('local-zfs',4),name='packer-storage-13.7.0-1')
                else:main.assert_not_called()

    def assert_clone_refusal(self,plan=None,pattern='clone source 902',**main):
        self.storage_plan();self.plan=plan or self.storage_vm(['create'])
        with patch('maintenance_apply.subprocess.run',side_effect=self.run_command),\
                patch('maintenance_apply.check_clone_source.main',**main):
            with self.assertRaisesRegex(SystemExit,pattern):execute('normal',True,self.lock,workdir='storage')
        self.assertFalse(any(cmd[:2]==['terraform','apply'] for cmd in self.commands))
        # Nothing has changed yet, so a failed check must not leave a held lock.
        self.assertFalse((self.lock/'operation.json').exists())
        self.assertFalse(self.output.exists())

    def test_missing_clone_source_refuses_before_apply(self):
        self.assert_clone_refusal(return_value=1)

    def test_unreadable_clone_inputs_refuse_and_release_lock(self):
        no_vmid=self.storage_vm(['create']);del no_vmid['variables']
        no_root=self.storage_vm(['create'])
        no_root['resource_changes'][0]['change']['after']['disk']=[{'interface':'virtio1','datastore_id':'k3s-block','size':64}]
        no_name=self.storage_vm(['create']);del no_name['variables']['storage_template_name']
        empty_name=self.storage_vm(['create']);empty_name['variables']['storage_template_name']['value']=''
        for name,plan in [('no storage_template_vmid',no_vmid),('no virtio0',no_root),
                          ('no storage_template_name',no_name),('empty storage_template_name',empty_name)]:
            with self.subTest(name):
                # The check itself would pass: a missing input alone must refuse (fail closed).
                self.commands=[];self.assert_clone_refusal(plan,'Refusing apply: clone source',return_value=0)

    def test_clone_check_error_releases_lock(self):
        for error in [ssl.SSLError('bad certificate'),urllib.error.URLError('refused')]:
            with self.subTest(error=error):
                self.commands=[];self.assert_clone_refusal(side_effect=error)

    def k3s_creates(self,*vmids):
        changes=[vm(a,['delete','create']) for a in (K3S_MASTER,K3S_WORKER,K3S_WORKER1)]
        for change,vmid in zip(changes,vmids):change['change']['after']['clone'][0]['vm_id']=vmid
        return {'resource_changes':changes,'variables':{'base_vm_name':{'value':BASE}}}

    def test_k3s_create_checks_clone_source_by_plan(self):
        order=[]
        def record(args,**kwargs):
            order.append(args[0]);return self.run_command(args,**kwargs)
        self.clone.side_effect=lambda *a,**k:order.append('clone') or 0
        self.saved_plan();self.plan=self.k3s_creates()
        with patch('maintenance_apply.subprocess.run',side_effect=record):execute('normal',True,self.lock)
        # Once per distinct template, by the manifest name, with no root-disk comparison (the clone grows virtio0).
        self.clone.assert_called_once_with(901,name=BASE)
        self.assertLess(order.index('clone'),order.index('kubectl'))
        self.assertIn(['terraform','apply','plan.tfplan'],self.commands)
        self.clone.reset_mock();self.commands=[];self.plan=self.k3s_creates(901,902)
        with patch('maintenance_apply.subprocess.run',side_effect=self.run_command):execute('normal',True,self.lock)
        self.assertEqual(sorted(c.args for c in self.clone.call_args_list),[(901,),(902,)])
        self.assertTrue(all(c.kwargs=={'name':BASE} for c in self.clone.call_args_list))

    def assert_refused_before_drain(self,pattern):
        with patch('maintenance_apply.subprocess.run',side_effect=self.run_command):
            with self.assertRaisesRegex(SystemExit,pattern):execute('normal',True,self.lock)
        self.assertFalse(any(cmd[0]=='kubectl' or cmd[:2]==['terraform','apply'] for cmd in self.commands))
        # Nothing has changed yet, so the refusal must not strand the maintenance lock.
        self.assertFalse((self.lock/'operation.json').exists())
        self.assertFalse(self.output.exists())

    def test_canary_create_checks_901_and_does_not_drain(self):
        # PR B's apply (D50(h)): a create, not a replace, so no drain; the clone check still names the template.
        self.saved_plan()
        self.plan={'resource_changes':[vm(CANARY,['create']),{'address':'module.canary.terraform_data.generation',
                   'type':'terraform_data','name':'generation','change':{'actions':['create'],'before':None,'after':{}}}],'variables':VARS}
        with patch('maintenance_apply.subprocess.run',side_effect=self.run_command):execute('normal',True,self.lock)
        self.clone.assert_called_once_with(901,name=BASE)
        self.assertFalse(any(cmd[0]=='kubectl' for cmd in self.commands))
        self.assertIn(['terraform','apply','plan.tfplan'],self.commands)
        output=dict(line.split('=',1) for line in self.output.read_text().splitlines())
        self.assertEqual((output['has_changes'],json.loads(output['drained_nodes'])),('true',[]))

    def test_canary_delete_does_not_drain(self):
        # PR C's apply (D50(h)): a destroy of the stopped canary is no k3s replace and clones nothing.
        self.saved_plan()
        self.plan={'resource_changes':[vm(CANARY,['delete']),{'address':'module.canary.terraform_data.generation',
                   'type':'terraform_data','name':'generation','change':{'actions':['delete'],'before':{},'after':None}}],'variables':VARS}
        with patch('maintenance_apply.subprocess.run',side_effect=self.run_command):execute('normal',True,self.lock)
        self.clone.assert_not_called()
        self.assertFalse(any(cmd[0]=='kubectl' for cmd in self.commands))
        self.assertIn(['terraform','apply','plan.tfplan'],self.commands)
        output=dict(line.split('=',1) for line in self.output.read_text().splitlines())
        self.assertEqual((output['has_changes'],json.loads(output['drained_nodes'])),('true',[]))
        self.assertFalse((self.lock/'operation.json').exists())

    def test_k3s_clone_refusal_releases_lock_before_drain(self):
        self.saved_plan();self.plan=self.k3s_creates();self.clone.return_value=1
        self.assert_refused_before_drain('clone source 901')
        self.clone.assert_called_once_with(901,name=BASE)

    def test_new_master_with_a_kept_worker_refuses_before_the_clone_check_and_the_drain(self):
        for saved in [True,False]:
            with self.subTest(saved=saved):
                if saved:self.saved_plan()
                self.commands=[];self.clone.reset_mock()
                self.plan={'resource_changes':[vm(K3S_MASTER,['delete','create']),vm(K3S_WORKER,['no-op']),vm(K3S_WORKER1,['no-op'])],'variables':VARS}
                with patch('maintenance_apply.subprocess.run',side_effect=self.run_command):
                    with self.assertRaisesRegex(SystemExit,'Refusing apply: this plan creates a control-plane VM'):execute('normal',saved,self.lock)
                self.clone.assert_not_called()
                self.assertFalse(any(cmd[0]=='kubectl' or cmd[:2]==['terraform','apply'] for cmd in self.commands))
                self.assertFalse((self.lock/'operation.json').exists())
                self.assertFalse(self.output.exists())

    def test_k3s_plan_without_base_vm_name_is_refused(self):
        self.saved_plan()
        # Control: the complete plan applies, so each refusal below comes from the missing input alone.
        self.plan=self.k3s_creates()
        with patch('maintenance_apply.subprocess.run',side_effect=self.run_command):execute('normal',True,self.lock)
        self.assertIn(['terraform','apply','plan.tfplan'],self.commands)
        no_vars=self.k3s_creates();del no_vars['variables']
        no_name=self.k3s_creates();del no_name['variables']['base_vm_name']
        empty_name=self.k3s_creates();empty_name['variables']['base_vm_name']['value']=''
        no_clone=self.k3s_creates();del no_clone['resource_changes'][1]['change']['after']['clone']
        for name,plan in [('no variables',no_vars),('no base_vm_name',no_name),('empty base_vm_name',empty_name),
                          ('create without clone',no_clone)]:
            with self.subTest(name):
                self.commands=[];self.output.unlink(missing_ok=True);self.plan=plan
                self.assert_refused_before_drain('Refusing apply: clone source')

    def test_storage_create_still_checks_root_disk(self):
        self.storage_plan();self.plan=self.storage_vm(['create'])
        with patch('maintenance_apply.subprocess.run',side_effect=self.run_command):execute('normal',True,self.lock,workdir='storage')
        self.clone.assert_called_once_with(902,('local-zfs',4),name='packer-storage-13.7.0-1')

    def storage_replace(self,actions=('delete','create')):
        disk=lambda i,**k:{'interface':i,'datastore_id':'k3s-block','path_in_datastore':'9990/'+i,'size':64,**k}
        self.storage_plan();self.plan=self.storage_vm(list(actions));change=self.plan['resource_changes'][0]['change']
        root={'interface':'virtio0','datastore_id':'local-zfs','size':4}
        change['before']={'disk':[disk('virtio1'),disk('virtio2'),{**root,'path_in_datastore':'vm-250-disk-0'}]}
        change['after']={'disk':[disk('virtio1'),disk('virtio2'),root]} if 'delete' not in actions or 'create' in actions else None
        return change

    def run_storage(self,refusal=None):
        self.commands=[]
        with patch('maintenance_apply.subprocess.run',side_effect=self.run_command):
            if refusal is None:execute('normal',True,self.lock,workdir='storage')
            else:
                with self.assertRaisesRegex(SystemExit,'Refusing apply: storage guard: .*'+refusal) as caught:
                    execute('normal',True,self.lock,workdir='storage')
        self.assertEqual(['terraform','apply','plan.tfplan'] in self.commands,refusal is None)
        self.assertFalse((self.lock/'operation.json').exists())
        return None if refusal is None else str(caught.exception)

    def attachment(self,attacher='org.democratic-csi.node-manual'):
        # attached=False: an attachment on its way in or out counts too.
        return {'spec':{'attacher':attacher,'nodeName':'worker','source':{'persistentVolumeName':'sonarr'}},'status':{'attached':False}}

    def status(self,**states):
        for row in self.vms:
            if row['name'].replace('-','_') in states:row['status']=states[row['name'].replace('-','_')]

    def test_storage_delete_on_a_drained_cluster_applies(self):
        self.storage_replace();self.drained()
        for self.attachments in ([],[self.attachment('csi.example.com')]):
            with self.subTest(attachments=self.attachments):
                self.run_storage()
                # Nodes first: once every node is cordoned no new volume arrives, so the volume read stays true.
                self.assertEqual([c for c in self.commands if c[0]=='kubectl'],
                                 [['kubectl','get',kind,'-o','json','--request-timeout=30s'] for kind in ('nodes','volumeattachments')])

    def test_storage_delete_refused_then_drained_applies(self):
        # The way out of a refusal: drain, then re-run the failed job with the same saved plan.
        self.storage_replace();self.run_storage('nodes not cordoned: .*worker')
        self.drained();self.run_storage()

    def test_storage_delete_with_an_attached_volume(self):
        self.storage_replace();self.drained();self.attachments=[self.attachment()]
        self.run_storage('sonarr on worker')
        self.status(worker='stopped');self.run_storage('sonarr on worker')

    def test_running_k3s_vm_that_is_no_node(self):
        self.storage_replace();self.drained();self.nodes.pop()
        self.run_storage('not nodes: held-worker')

    def test_running_node_that_is_not_ready(self):
        # A hung worker can be force-detached: no attachment is left, but it may still write over its session.
        self.storage_replace();self.drained();worker=self.nodes[0]
        for status in ({'conditions':[{'type':'Ready','status':'Unknown'}]},{'conditions':[{'type':'Ready','status':'False'}]},{}):
            with self.subTest(status=status):worker['status']=status;self.run_storage('not Ready: worker$')
        self.status(worker='stopped');self.run_storage()

    def test_stopped_twin_does_not_hide_a_running_vm(self):
        # Proxmox allows two VMs with one name (a restored copy).
        self.storage_replace();self.fail='kubectl get nodes';self.status(master='stopped',held_worker='stopped')
        self.vms.append({'vmid':950,'name':'worker','tags':'k3s','status':'stopped'});self.run_storage('not stopped: worker$')

    def test_silent_cluster_needs_stopped_vms(self):
        self.storage_replace();self.drained();nodes=self.nodes
        for fail,found in [('kubectl get nodes',nodes),('kubectl get volumeattachments',nodes),(None,[])]:
            with self.subTest(fail=fail):
                self.fail,self.nodes=fail,found
                self.status(master='running',worker='running',held_worker='running');self.run_storage('does not answer.*master')
                self.status(master='stopped',worker='stopped',held_worker='stopped');self.run_storage()

    def test_silent_cluster_status_unknown_or_absent(self):
        self.storage_replace();self.fail='kubectl get nodes'
        self.status(master='stopped',worker='unknown',held_worker='stopped');self.run_storage('not stopped: worker$')
        del next(r for r in self.vms if r['name']=='worker')['status'];self.run_storage('not stopped: worker$')

    def test_no_k3s_vm_listed_refuses(self):
        self.storage_replace();self.drained()
        self.vms=[{'vmid':300,'name':'lab','tags':'k3s-lab','status':'stopped'},{'vmid':101,'name':'s','status':'running'},
                  {'vmid':901,'name':'t','tags':'k3s','status':'stopped','template':1}]
        for self.fail in (None,'kubectl get nodes'):
            with self.subTest(fail=self.fail):self.run_storage('no k3s VM')

    def test_storage_guard_error_releases_the_lock(self):
        self.storage_replace();self.drained();self.pve.side_effect=urllib.error.URLError('secret-detail')
        self.assertNotIn('secret-detail',self.run_storage('URLError'))

    def test_storage_data_disks_must_stay(self):
        for name,edit in [('missing',lambda d:d.pop(0)),('other path',lambda d:d[0].update(path_in_datastore='9990/other')),
                          ('other size',lambda d:d[0].update(size=65))]:
            with self.subTest(name):
                edit(self.storage_replace()['after']['disk']);self.drained();self.run_storage('data disk virtio1 ')
                self.assertFalse(any(c[0]=='kubectl' for c in self.commands))

    def test_plain_storage_delete_is_refused(self):
        self.storage_replace(['delete']);self.drained();self.run_storage('virtio1')

    def test_half_created_storage_vm_can_be_replaced(self):
        change=self.storage_replace();change['before']['disk']=change['before']['disk'][-1:];self.drained();self.run_storage()

    def test_storage_plan_without_a_delete_asks_no_cluster(self):
        self.storage_replace(['update']);self.run_storage()
        self.assertFalse(any(c[0]=='kubectl' for c in self.commands));self.pve.assert_not_called()

    def test_adoption_violation_refuses_and_releases_lock(self):
        # The half-built-VM retry: an import whose disk differs from the config (C1).
        self.plan={'resource_changes':[vm(K3S_MASTER,['update'],importing=True,disk=[{'interface':'virtio0','datastore_id':'vm-pool','size':95}])],
                   'variables':{'base_vm_name':{'value':BASE}}}
        for saved in [True,False]:
            with self.subTest(saved=saved):
                if saved:self.saved_plan()
                self.commands=[]
                with patch('maintenance_apply.subprocess.run',side_effect=self.run_command):
                    with self.assertRaisesRegex(SystemExit,'(?i)adoption gate'):execute('normal',saved,self.lock)
                self.assertFalse(any(cmd[0]=='kubectl' or cmd[:2]==['terraform','apply'] for cmd in self.commands))
                self.assertFalse((self.lock/'operation.json').exists())
                self.assertFalse(self.output.exists())

    def test_destroy_refused_while_import_blocks_remain(self):
        # C1: after a destroy, a leftover import of pve/200 would fail the recreate with the cluster gone and the lock held.
        Path('imports.tf').write_text('import {\n  to = module.master_nodes[0].proxmox_virtual_environment_vm.vm\n  id = "pve/200"\n}\n')
        import maintenance_apply
        with patch('maintenance_apply.acquire',wraps=maintenance_apply.acquire) as acquire,\
                patch('maintenance_apply.subprocess.run',side_effect=self.run_command):
            with self.assertRaisesRegex(SystemExit,'PR B'):execute('destroy',False,self.lock)
        acquire.assert_not_called()
        self.assertEqual(self.commands,[])

    def test_destroy_checks_clone_source_before_destroy(self):
        locked=[]
        self.clone.side_effect=lambda *a,**k:locked.append((self.lock/'operation.json').exists()) or 0
        with patch('maintenance_apply.subprocess.run',side_effect=self.run_command):execute('destroy',False,self.lock)
        self.clone.assert_called_once_with(901,name=BASE)
        self.assertEqual(locked,[True])  # after the lock (I6)
        self.assertIn(['terraform','destroy','-auto-approve'],self.commands)
        tfvars=(self.root/'terraform.tfvars').read_text()
        def refuse(setup):
            self.commands=[];self.clone.reset_mock();self.clone.side_effect=None;self.clone.return_value=0
            setup()
            with patch('maintenance_apply.subprocess.run',side_effect=self.run_command):
                with self.assertRaisesRegex(SystemExit,'clone source'):execute('destroy',False,self.lock)
            self.assertFalse(any(cmd[:2] in (['terraform','destroy'],['terraform','apply']) for cmd in self.commands))
            self.assertFalse((self.lock/'operation.json').exists())
            (self.root/'terraform.tfvars').write_text(tfvars);os.environ['TF_VAR_base_vm_name']=BASE
        for name,setup in [('failing check',lambda:setattr(self.clone,'return_value',1)),
                           ('no k3s_template_vmid line',lambda:(self.root/'terraform.tfvars').write_text('master_count = 1\n')),
                           ('no TF_VAR_base_vm_name',lambda:os.environ.pop('TF_VAR_base_vm_name')),
                           ('empty TF_VAR_base_vm_name',lambda:os.environ.update(TF_VAR_base_vm_name=''))]:
            with self.subTest(name):refuse(setup)

class JointTests(unittest.TestCase):
    """execute_joint against a small fake cluster: cordon and uncordon change it, and the clock only moves on a sleep."""
    def setUp(self):
        WorkflowTests.setUp(self)
        for node in self.nodes:node['status']={'conditions':[{'type':'Ready','status':'True'}]}
        for root in ('.','storage'):
            Path(root).mkdir(exist_ok=True);(Path(root)/'plan.tfplan').write_bytes(b'fixture');(Path(root)/'plan.exitcode').write_text('2\n')
        data={'interface':'virtio1','datastore_id':'','path_in_datastore':'9990/retained','size':64}
        root={'interface':'virtio0','datastore_id':'local-zfs','size':4}
        storage=vm(STORAGE,REPLACE);storage['change'].update(before={'disk':[data,root]},after={'disk':[dict(data),dict(root)]})
        self.plans={None:{'resource_changes':[vm(a,REPLACE) for a in (K3S_MASTER,K3S_WORKER,K3S_WORKER1)],'variables':dict(VARS)},
                    'storage':{'resource_changes':[storage],'variables':{'storage_template_vmid':{'value':902},
                                                                        'storage_template_name':{'value':'packer-storage-13.7.0-1'}}}}
        self.reads=[];self.stages=[];self.now=0
        clock=patch.multiple('maintenance_apply.time',monotonic=lambda:self.now,sleep=self.sleep);clock.start();self.addCleanup(clock.stop)

    def sleep(self,seconds):self.now+=seconds

    def run_command(self,args,**kwargs):
        cwd=kwargs.get('cwd');self.commands.append(args);self.calls.append((cwd,args))
        record=json.loads((self.lock/'operation.json').read_text());self.assertEqual(record['operation'],'terraform-joint')
        self.stages.append(record['stage'])
        if self.fail and self.fail in (cwd or '.')+': '+' '.join(args):raise subprocess.CalledProcessError(1,args)
        out={}
        if args[:3]==['terraform','show','-json']:
            self.assertIs(kwargs['capture_output'],True);out=self.plans[cwd]
        if args[:2] in (['kubectl','cordon'],['kubectl','uncordon']):
            next(n for n in self.nodes if n['metadata']['name']==args[2])['spec']={'unschedulable':args[1]=='cordon'}
        if args[:3]==['kubectl','get','nodes']:out={'items':self.nodes}
        if args[:3]==['kubectl','get','volumeattachments']:
            # One entry per read, the last one repeats; None is an API that does not answer.
            # The CSI attacher runs on the master: once that is drained, nothing detaches any more.
            step=self.reads.pop(0) if len(self.reads)>1 and not self.kubectl('drain')[2:] else (self.reads or [[]])[0]
            if step is None:raise subprocess.CalledProcessError(1,args)
            out={'items':step}
        return subprocess.CompletedProcess(args,0,stdout=json.dumps(out))

    def joint(self,error=None,pattern=''):
        with patch('maintenance_apply.subprocess.run',side_effect=self.run_command):
            if error is None:return maintenance_apply.execute_joint(self.lock)
            with self.assertRaisesRegex(error,pattern) as caught:maintenance_apply.execute_joint(self.lock)
        self.assertFalse(self.output.exists())
        return str(caught.exception)

    def applies(self):return [cwd for cwd,a in self.calls if a[:2]==['terraform','apply']]
    def kubectl(self,verb):return [a[2] for a in self.commands if a[:2]==['kubectl',verb]]
    def held(self):
        path=self.lock/'operation.json'
        return json.loads(path.read_text())['stage'] if path.exists() else None

    def attachment(self):return {'spec':{'attacher':'org.democratic-csi.node-manual','nodeName':'worker','source':{'persistentVolumeName':'sonarr'}}}

    def test_order(self):
        self.joint()
        kinds=[' '.join(a[:2]) if a[0]!='terraform' else (cwd or 'k3s')+' '+a[1] for cwd,a in self.calls]
        self.assertEqual(kinds,['k3s init','k3s show','storage init','storage show','kubectl get']+['kubectl cordon']*2+['kubectl drain']*2+['kubectl get']*2
                         +['kubectl drain']+['kubectl get']*2+['storage apply','k3s apply'])
        self.assertEqual(self.kubectl('drain'),['worker','held-worker','master'])
        self.assertTrue(all(a[3:]==DRAIN for a in self.commands if a[:2]==['kubectl','drain']))
        self.assertTrue(all(a==['terraform','apply','plan.tfplan'] for a in self.commands if a[:2]==['terraform','apply']))
        self.assertEqual(self.stages[-2:],['applying','applying-k3s']);self.assertEqual(set(self.stages[:-2]),{'acquired'})
        self.assertIsNone(self.held())
        self.assertEqual(self.output.read_text(),'has_changes=true\ndrained_nodes=["worker","master"]\n')

    def test_any_refusal_comes_before_the_cordon(self):
        def template(missing):return lambda:setattr(self.clone,'side_effect',lambda v,*a,**k:int(v==missing))
        def actions(root,i,value):return lambda:self.plans[root]['resource_changes'][i]['change'].update(actions=value)
        def adopt(root):return lambda:self.plans[root]['resource_changes'].append(vm(CANARY,['update'],importing=True,disk=[]))
        for name,setup,pattern in [('no k3s template',template(901),'clone source 901'),('no storage template',template(902),'clone source 902'),
                                   ('data disk',lambda:self.plans['storage']['resource_changes'][0]['change']['after']['disk'].pop(0),'data disk virtio1'),
                                   ('k3s adoption',adopt(None),'adoption gate'),('storage adoption',adopt('storage'),'adoption gate'),
                                   ('kept worker',actions(None,1,['no-op']),'keeps worker VMs'),
                                   ('storage update',actions('storage',0,['update']),'joint rebuild'),
                                   ('init fails',lambda:setattr(self,'fail','storage: terraform init'),'CalledProcessError'),
                                   ('show fails',lambda:setattr(self,'fail','.: terraform show'),'CalledProcessError')]:
            with self.subTest(name):
                self.doCleanups();self.setUp();setup();self.joint(SystemExit,'Refusing apply: .*'+pattern)
                self.assertFalse(any(a[0]=='kubectl' for a in self.commands));self.assertEqual((self.applies(),self.held()),([],None))

    def test_waits_for_the_last_volume(self):
        self.reads=[[self.attachment()],[self.attachment()],[]];self.joint()
        self.assertEqual((self.now,self.applies()),(20,['storage',None]))

    def test_read_error_while_waiting_is_not_drained(self):
        self.pve.side_effect=[urllib.error.URLError('secret-detail'),self.vms,self.vms];self.joint()
        self.assertEqual((self.now,self.applies()),(10,['storage',None]))

    def test_silent_cluster_while_waiting_is_not_drained(self):
        self.reads=[None,[]];self.joint()
        self.assertEqual((self.now,self.applies()),(10,['storage',None]))

    def test_read_error_until_the_limit_stops(self):
        self.pve.side_effect=urllib.error.URLError('secret-detail')
        self.assertNotIn('secret-detail',self.joint(SystemExit,'storage guard: .*URLError.*nothing was replaced'))
        self.assertEqual((self.now,self.applies(),self.held()),(600,[],None))

    def test_stuck_volume_brings_the_house_back(self):
        self.reads=[[self.attachment()]];self.joint(SystemExit,'storage guard: .*sonarr on worker.*nothing was replaced, nodes uncordoned')
        self.assertEqual(self.kubectl('uncordon'),['worker','master'])  # held-worker was cordoned before this run
        self.assertNotIn('master',self.kubectl('drain'))
        self.assertEqual((self.now,self.applies(),self.held()),(600,[],None))

    def test_failed_cordon_brings_the_house_back(self):
        self.fail='kubectl cordon master';self.joint(SystemExit,'cordon.*nothing was replaced, nodes uncordoned')
        self.assertEqual(self.kubectl('uncordon'),['worker','master'])  # a failed cordon may still have reached the API
        self.assertEqual((self.kubectl('drain'),self.applies(),self.held()),([],[],None))

    def test_unreadable_nodes_stop_before_the_cordon(self):
        self.fail='kubectl get nodes';self.joint(SystemExit,'nodes could not be read')
        self.assertEqual((self.kubectl('cordon'),self.kubectl('uncordon'),self.applies(),self.held()),([],[],[],None))

    def test_failed_uncordon_keeps_the_lock(self):
        self.reads=[[self.attachment()]];self.fail='kubectl uncordon worker';self.joint(RuntimeError,'still cordoned: worker;.*lock')
        self.assertEqual(self.kubectl('uncordon'),['worker','master'])
        self.assertEqual((self.applies(),self.held()),([],'acquired'))

    def test_lost_lock_stops_without_touching_the_cluster(self):
        # Someone else's record: this run may neither uncordon nor apply.
        def steal(seconds):
            path=self.lock/'operation.json';path.write_text(json.dumps({**json.loads(path.read_text()),'nonce':'0'*64}))
        self.reads=[[self.attachment()]]
        with patch('maintenance_apply.time.sleep',side_effect=steal),self.assertRaises(Exception) as caught:self.joint(SystemExit)
        self.assertNotIsInstance(caught.exception,(SystemExit,AssertionError))
        self.assertEqual((self.kubectl('uncordon'),self.applies()),([],[]))

    def test_failed_drain_with_everything_detached_goes_on(self):
        self.fail='kubectl drain worker';self.joint()
        self.assertEqual((self.kubectl('drain'),self.applies()),(['worker','held-worker','master'],['storage',None]))

    def test_volume_check_runs_again_after_the_master_drain(self):
        seen=[]
        def run(args,**kwargs):
            if args[:3]==['kubectl','drain','master']:self.reads=[[self.attachment()]];seen.append('drained')
            return self.run_command(args,**kwargs)
        with patch('maintenance_apply.subprocess.run',side_effect=run),self.assertRaisesRegex(SystemExit,'sonarr on worker'):
            maintenance_apply.execute_joint(self.lock)
        self.assertEqual((seen,self.applies(),self.held()),(['drained'],[],None))

    def test_failed_storage_apply_never_touches_k3s(self):
        self.fail='storage: terraform apply';self.joint(subprocess.CalledProcessError)
        self.assertEqual((self.applies(),self.held(),self.kubectl('uncordon')),(['storage'],'applying',[]))

    def test_failed_k3s_apply_keeps_the_lock(self):
        self.fail='.: terraform apply';self.joint(subprocess.CalledProcessError)
        self.assertEqual((self.applies(),self.held()),(['storage',None],'applying-k3s'))

    def test_missing_plan_takes_no_lock(self):
        for root in ('.','storage'):
            for name,value in [('plan.exitcode','0'),('plan.exitcode',None),('plan.tfplan',None)]:
                with self.subTest(root=root,name=name,value=value):
                    self.doCleanups();self.setUp();path=Path(root)/name
                    path.write_text(value) if value else path.unlink()
                    self.joint(ValueError,'PR plan');self.assertEqual((self.commands,self.held()),([],None))

    def test_cli_refuses_mixed_options(self):
        for args,why in [(['--joint'],'--joint'),(['--joint','--saved-plan','--mode','normal'],'--joint'),
                         (['--joint','--saved-plan','--chdir','storage'],'--joint'),(['--saved-plan'],'--mode')]:
            with self.subTest(args=args):
                run=subprocess.run([sys.executable,str(ROOT/'scripts/maintenance_apply.py'),*args],capture_output=True,text=True)
                self.assertEqual(run.returncode,2,run.stderr);self.assertRegex(run.stderr,'error: .*'+why)
                self.assertNotIn('unrecognized',run.stderr)

class PreflightTests(unittest.TestCase):
    """apply_preflight.py against fake terraform: no lock helper is imported, so no lock can be taken."""
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.cwd=os.getcwd();os.chdir(self.tmp.name);self.addCleanup(os.chdir,self.cwd)
        self.calls=[];self.state={'.':{'lineage':'L','serial':7},'storage':{'lineage':'S','serial':3}};self.fail=None
        spec=importlib.util.spec_from_file_location('apply_preflight',ROOT/'scripts/apply_preflight.py')
        self.module=importlib.util.module_from_spec(spec);spec.loader.exec_module(self.module)
        run=patch.object(self.module.subprocess,'run',side_effect=self.run_command);run.start();self.addCleanup(run.stop)
        self.output=Path(self.tmp.name)/'output';self.plans={}
        env=patch.dict(os.environ,{'GITHUB_OUTPUT':str(self.output)});env.start();self.addCleanup(env.stop)

    def run_command(self,args,**kwargs):
        self.calls.append((kwargs.get('cwd'),args))
        if self.fail and self.fail in ' '.join(args):raise subprocess.CalledProcessError(1,args)
        if args[:2]==['terraform','show']:
            self.assertIs(kwargs['capture_output'],True)  # a plan may hold secrets
            return subprocess.CompletedProcess(args,0,stdout=json.dumps(self.plans[kwargs['cwd']]))
        return subprocess.CompletedProcess(args,0,stdout=json.dumps(self.state[kwargs['cwd']]))

    def saved(self,root,code,lineage,serial,zipped=True):
        Path(root).mkdir(exist_ok=True);(Path(root)/'plan.exitcode').write_text(code+'\n')
        if zipped:
            with zipfile.ZipFile(Path(root)/'plan.tfplan','w') as z:z.writestr('tfstate',json.dumps({'lineage':lineage,'serial':serial}))
        else:(Path(root)/'plan.tfplan').write_bytes(b'fixture')

    def test_fresh_changed_plan_passes_and_unchanged_roots_run_nothing(self):
        self.saved('.','2','L',7);self.saved('storage','0','S',1)  # the unchanged root is not compared
        self.module.main()
        self.assertEqual(self.calls,[('.',['terraform','init','-input=false']),('.',['terraform','state','pull'])])
        self.calls=[];self.saved('.','0','L',1);self.saved('storage','2','S',3)
        self.module.main()
        self.assertEqual([cwd for cwd,_ in self.calls],['storage','storage'])
        self.calls=[];self.saved('storage','0','S',3)
        self.module.main()
        self.assertEqual(self.calls,[])  # a no-change merge never runs terraform

    def test_stale_or_unreadable_plan_refuses(self):
        for root,other in (('.','storage'),('storage','.')):
            for name,plan,fail,pattern in [('serial',('L',6),None,'saved plan is stale'),('lineage',('X',7),None,'saved plan is stale'),
                                           ('not a zip',None,None,'could not be compared'),('init fails',('L',7),'init','could not be compared'),
                                           ('state pull fails',('L',7),'state pull','could not be compared')]:
                with self.subTest(root=root,name=name):
                    self.state={root:{'lineage':'L','serial':7}};self.fail=fail
                    self.saved(other,'0','-',0)
                    if plan:self.saved(root,'2',*plan)
                    else:self.saved(root,'2','',0,zipped=False)
                    with self.assertRaisesRegex(SystemExit,'Refusing apply: saved plan .*%s.* \\(root %s\\)'%(pattern.replace('saved plan ',''),re.escape(root))):self.module.main()
                    self.assertFalse(any(a[0]!='terraform' or a[1] in('apply','destroy','plan') for _,a in self.calls))

    def both(self,k3s,storage):
        self.saved('.','2','L',7);self.saved('storage','2','S',3)
        self.plans={'.':{'resource_changes':[vm(a,actions) for a,actions in zip((K3S_MASTER,K3S_WORKER,K3S_WORKER1),k3s)]},
                    'storage':{'resource_changes':[vm(STORAGE,storage)]}}

    def test_joint_rebuild_passes_and_says_so(self):
        for storage in (REPLACE,['create','delete']):
            for every in (False,True):
                with self.subTest(storage=storage,every=every):
                    self.output.unlink(missing_ok=True);self.both([REPLACE]*3,storage);self.module.main(every)
                    self.assertEqual(self.output.read_text(),'joint=true\n')

    def test_other_changes_of_both_roots_are_refused(self):
        for name,k3s,storage in [('worker-only replace',[['no-op'],REPLACE,['no-op']],REPLACE),
                                 ('storage update',[REPLACE]*3,['update']),('storage delete',[REPLACE]*3,['delete']),
                                 ('storage create',[REPLACE]*3,['create']),('first bootstrap',[['create']]*3,REPLACE),
                                 ('k3s update',[['update']]*3,REPLACE)]:
            with self.subTest(name):
                self.both(k3s,storage)
                with self.assertRaisesRegex(SystemExit,'one root \\(D25\\)'):self.module.main()
                self.assertFalse(self.output.exists())

    def test_stale_plan_of_a_joint_rebuild_is_refused(self):
        for root in ('.','storage'):
            with self.subTest(root=root):
                self.both([REPLACE]*3,REPLACE);self.saved(root,'2','X',1)
                with self.assertRaisesRegex(SystemExit,'saved plan is stale \\(root %s\\)'%re.escape(root)):self.module.main()
                self.assertFalse(self.output.exists())

    def test_unreadable_plan_of_a_joint_rebuild_is_refused(self):
        self.both([REPLACE]*3,REPLACE);self.fail='terraform show'
        with self.assertRaisesRegex(SystemExit,'could not be read \\(CalledProcessError\\)'):self.module.main()
        self.assertFalse(self.output.exists())

    def test_one_root_never_reads_a_plan(self):
        self.saved('.','2','L',7);self.saved('storage','0','S',3);self.module.main(every=True)
        self.assertFalse(any(a[1]=='show' for _,a in self.calls));self.assertFalse(self.output.exists())

    def test_no_saved_plan_is_left_to_maintenance_apply(self):
        self.module.main()  # dispatch and destroy mode download nothing
        self.assertEqual(self.calls,[])

    def test_all_compares_unchanged_roots_too(self):
        self.saved('.','0','L',7);self.saved('storage','0','S',2)
        with self.assertRaisesRegex(SystemExit,'saved plan is stale \\(root storage\\)'):self.module.main(every=True)

    def test_takes_no_lock_and_runs_before_the_first_lock(self):
        import yaml
        self.assertNotIn('maintenance_lock',(ROOT/'scripts/apply_preflight.py').read_text())
        steps=yaml.safe_load((ROOT/'.github/workflows/apply.yml').read_text())['jobs']['apply']['steps']
        runs=[s.get('run','') for s in steps]
        check=next(i for i,r in enumerate(runs) if 'apply_preflight.py' in r)
        self.assertEqual(runs[check].strip(),'python3 scripts/apply_preflight.py')
        self.assertNotIn('if',steps[check])  # also on an unknown event; without plan files it does nothing
        self.assertLess(next(i for i,s in enumerate(steps) if s.get('name')=='Download Terraform plan and exitcode from S3'),check)
        self.assertLess(check,next(i for i,r in enumerate(runs) if 'maintenance_apply.py' in r))
        plan=yaml.safe_load((ROOT/'.github/workflows/validate-and-plan.yml').read_text())['jobs']['validate-and-plan']['steps']
        names=[s.get('name') for s in plan]
        self.assertEqual(plan[names.index('Self-test the stale plan check')]['run'].strip(),'python3 scripts/apply_preflight.py --all')
        self.assertLess(names.index('Create storage root plan'),names.index('Self-test the stale plan check'))
        self.assertLess(names.index('Self-test the stale plan check'),names.index('Upload Terraform plan and exitcode to S3'))

class K3sReplaceGuardTests(unittest.TestCase):
    PLAN={'resource_changes':[
        vm(K3S_WORKER,['delete','create']),
        vm(K3S_MASTER,['create','delete']),
        vm(K3S_WORKER1,['update']),
        vm('module.worker_nodes[2].proxmox_virtual_environment_vm.vm',['delete']),
        vm('module.worker_nodes[3].proxmox_virtual_environment_vm.vm',['create']),
        vm(CANARY,['create']),vm(CANARY,['delete','create']),
        vm('proxmox_vm_qemu.other',['delete','create']),
        {'address':'module.worker_nodes[0].null_resource.x','type':'null_resource','change':{'actions':['delete','create']}},
        {'address':'module.worker_nodes[0].terraform_data.generation','type':'terraform_data','change':{'actions':['delete','create']}},
        vm('module.worker_nodes[1].proxmox_vm_qemu.vm',['delete','create'],type='proxmox_vm_qemu')]}

    def test_only_replaces_of_k3s_vms_are_flagged(self):
        self.assertEqual(k3s_replacements(self.PLAN),[K3S_WORKER,K3S_MASTER])
        self.assertEqual(k3s_replacements({}),[])

    def test_new_master_must_take_every_worker(self):
        M,W0,W1=K3S_MASTER,K3S_WORKER,K3S_WORKER1
        for name,changes,refused in [
                ('first bootstrap',[(M,['create']),(W0,['create']),(W1,['create'])],False),
                ('full replace',[(M,['delete','create']),(W0,['delete','create']),(W1,['create','delete'])],False),
                ('worker-only replace',[(M,['no-op']),(W0,['delete','create']),(W1,['no-op'])],False),
                ('master update',[(M,['update']),(W0,['no-op']),(W1,['no-op'])],False),
                ('master replace, a worker removed',[(M,['delete','create']),(W0,['delete','create']),(W1,['delete'])],False),
                ('master-only replace',[(M,['delete','create']),(W0,['no-op']),(W1,['no-op'])],True),
                ('master gone, old workers',[(M,['create']),(W0,['no-op']),(W1,['no-op'])],True),
                ('master replace, one worker updated',[(M,['delete','create']),(W0,['delete','create']),(W1,['update'])],True),
                ('other modules and types',[(CANARY,['create']),(W0,['no-op'])],False)]:
            with self.subTest(name):
                message=new_master_keeps_workers({'resource_changes':[vm(a,actions) for a,actions in changes]})
                self.assertEqual(bool(message),refused,message)
                if refused:self.assertIn(M,message);self.assertIn(W1,message)
        self.assertEqual(new_master_keeps_workers({}),'')

    def test_replace_guard_cli_fails_only_on_a_refusal(self):
        script=ROOT/'scripts/k3s_replace_guard.py'
        run=lambda plan:subprocess.run([sys.executable,'-I',str(script)],input=json.dumps(plan),text=True,capture_output=True)
        ok=run(K3S_REPLACE)
        self.assertEqual(ok.returncode,0,ok.stderr);self.assertTrue(ok.stdout.startswith('NOTICE: '),ok.stdout);self.assertIn(K3S_WORKER,ok.stdout)
        self.assertEqual(run({'resource_changes':[]}).stdout.strip(),'No k3s VM replaces.')
        refused=run(self.PLAN)  # a created master beside an updated worker
        self.assertEqual(refused.returncode,1,refused.stderr)
        self.assertTrue(refused.stdout.startswith('NOTICE: '),refused.stdout);self.assertIn(K3S_MASTER,refused.stdout)
        self.assertIn('\nREFUSED: this plan creates a control-plane VM',refused.stdout)

class WiringTests(unittest.TestCase):
    def test_no_adoption_scaffolding_left(self):
        # D50(j), PR B: a leftover import of pve/200 fails any recreate, and telmate only served the forget.
        files=[*ROOT.glob('*.tf'),*(ROOT/'modules').rglob('*.tf')]
        self.assertGreater(len(files),4)
        for path in files:
            with self.subTest(path=str(path.relative_to(ROOT))):
                text=path.read_text()
                self.assertNotRegex(text,r'(?m)^\s*(import|removed)\s*\{')
                self.assertNotRegex(text,r'source\s*=\s*"telmate/')  # a required_providers entry

    def test_cleanup_deletes_the_plan_of_every_closed_pr_unless_a_rerun_needs_it(self):
        import yaml
        job=yaml.safe_load((ROOT/'.github/workflows/apply.yml').read_text())['jobs']['cleanup']
        # The condition reads two needs by name. Without apply in the list its result reads as empty (GitHub's
        # documented rule) and the delete also runs after a failed apply; without check-conditions it never runs.
        self.assertEqual(set(job['needs']),{'check-conditions','apply','trigger-ansible'})
        condition=' '.join(job['if'].split())
        # A status function is needed: without one a skipped apply job (unmerged, skip marker) skips the delete too.
        self.assertTrue(condition.startswith('!cancelled() && '),condition)
        for gate in ['always()','failure()','success()']:self.assertNotIn(gate,condition)
        results=['success','failure','cancelled','skipped']
        for event in ['pull_request','push','','workflow_dispatch']:
            for check in results:
                for apply in results:
                    expression=(condition[len('!cancelled() && '):].replace('&&',' and ').replace('github.event_name',repr(event))
                                .replace('needs.check-conditions.result',repr(check)).replace('needs.apply.result',repr(apply)))
                    # Kept after a failed or cancelled check or apply: a re-run of that job may still download the plan.
                    self.assertEqual(eval(expression,{'__builtins__':{}},{}),
                                     event!='workflow_dispatch' and check=='success' and apply in('success','skipped'),(event,check,apply))

    def test_runs_wait_in_line_and_a_newer_run_never_cancels_a_waiting_one(self):
        import yaml
        doc=yaml.safe_load((ROOT/'.github/workflows/apply.yml').read_text())
        # Without queue: max GitHub keeps one waiting run per group and a newer run cancels it: a merge that waited
        # behind a running apply was then never applied. Since every closed PR makes a run, that took only one more close.
        self.assertEqual(doc['concurrency'],{'group':'terraform-apply','cancel-in-progress':False,'queue':'max'})
        self.assertEqual([name for name,job in doc['jobs'].items() if 'concurrency' in job],[])

    def test_trigger_is_pull_request_closed_and_only_dispatch_skips_the_saved_plan(self):
        import yaml
        text=(ROOT/'.github/workflows/apply.yml').read_text()
        self.assertEqual(text.count('pull_request_target'),0)
        doc=yaml.safe_load(text)
        self.assertEqual(set(doc[True]),{'pull_request','workflow_dispatch'})
        self.assertEqual(doc[True]['pull_request'],
                         {'branches':['main'],'types':['closed'],'paths-ignore':['README.md','renovate.json']})
        job=doc['jobs']['apply']
        self.assertEqual(job['env']['EVENT_NAME'],'${{ github.event_name }}')
        # Outside check-conditions every event test is "not a dispatch": an unknown event needs a saved plan.
        conditions=[s['if'] for s in job['steps'] if 'github.event_name' in str(s.get('if',''))]+[doc['jobs']['cleanup']['if']]
        self.assertEqual(len(conditions),5)
        for condition in conditions:
            self.assertEqual(re.findall(r"github\.event_name\s*(\S+)\s*'([^']*)'",condition),[('!=','workflow_dispatch')],condition)
        run=next(s for s in job['steps'] if s.get('id')=='apply')['run']
        self.assertEqual(re.findall(r'\$EVENT_NAME"\s*(\S+)\s*(\S+)\s*\]',run),[('!=','workflow_dispatch')])

    def test_only_one_mutating_job_and_download_failure_cannot_reach_it(self):
        import yaml
        doc=yaml.safe_load((ROOT/'.github/workflows/apply.yml').read_text())
        job=doc['jobs']['apply']
        self.assertIn('/var/lib/homelab-maintenance:/maintenance',job['container']['volumes'])
        self.assertEqual(set(job['needs']),{'check-conditions'})
        condition=job['if']
        # Without a status function the implicit success() applies: a failed or cancelled check never applies.
        for gate in ['always()','cancelled()','failure()']:self.assertNotIn(gate,condition)
        for should_run in ['true','false']:
            allowed=eval(condition.replace('needs.check-conditions.outputs.should_run',repr(should_run)),{'__builtins__':{}},{})
            self.assertEqual(allowed,should_run=='true')
        # The saved plan comes from S3 inside this job, before the only mutation, so a failed download stops it.
        steps=job['steps']
        download=next(x for x in steps if x.get('name')=='Download Terraform plan and exitcode from S3')
        change=next(x for x in steps if 'maintenance_apply.py' in x.get('run',''))
        self.assertLess(steps.index(download),steps.index(change))
        # Exactly one of the joint step and the k3s step runs, and without a status function never after a failure.
        ifs={x['id']:x['if'] for x in steps if 'maintenance_apply.py' in x.get('run','')}
        self.assertEqual(list(ifs),['joint','apply','apply-storage'])
        for condition in ifs.values():
            for gate in ['always()','cancelled()','failure()']:self.assertNotIn(gate,condition)
        for joint in ['true','']:
            runs=[eval(ifs[i].replace('steps.preflight.outputs.joint',repr(joint)),{'__builtins__':{}},{}) for i in ('joint','apply')]
            self.assertEqual(runs,[joint=='true',joint!='true'])
        self.assertFalse(any(x.get('continue-on-error') for x in steps))
        for event in ['workflow_dispatch','pull_request','push','']:
            for mode in ['normal','drain','destroy']:
                expression=download['if'].replace('&&',' and ').replace('env.APPLY_MODE',repr(mode)).replace('github.event_name',repr(event))
                # Downloaded exactly when the mutation step passes --saved-plan.
                self.assertEqual(eval(expression,{'__builtins__':{}},{}),event!='workflow_dispatch' and mode!='destroy',(event,mode))
        # Artifacts of this public repo are downloadable by anyone, and a saved plan holds prior state.
        # An expression in run is pasted into the step script on the runner's disk, so secrets go through env.
        secret=re.compile(r'\$\{\{[^}]*\bsecrets\b',re.I)
        for workflow in (ROOT/'.github/workflows').glob('*.y*ml'):
            for other in yaml.safe_load(workflow.read_text())['jobs'].values():
                for step in other.get('steps',[]):
                    self.assertNotRegex(step.get('run',''),secret,workflow.name)
                    if str(step.get('uses','')).startswith('actions/upload-artifact'):
                        self.assertNotIn('plan.tfplan',str(step['with'].get('path','')),workflow.name)
        # Composite inputs can carry secrets (the plan bucket), so no expression may reach a composite script.
        for action in (ROOT/'.github/actions').glob('*/action.yml'):
            for step in yaml.safe_load(action.read_text())['runs']['steps']:
                self.assertNotIn('${{',step.get('run',''),action)
        mutation=[(name,step) for name,j in doc['jobs'].items() for step in j.get('steps',[])
                  if 'maintenance_apply.py' in step.get('run','')]
        self.assertEqual([name for name,_ in mutation],['apply']*3)
        # The storage root applies last and not in a joint rebuild, only where the k3s step applies a downloaded saved plan.
        storage=mutation[2][1]
        self.assertEqual(storage['id'],'apply-storage')
        self.assertLess(steps.index(change),steps.index(storage))
        self.assertEqual(storage['if'],download['if']+" && steps.preflight.outputs.joint != 'true'")
        for event in ['workflow_dispatch','pull_request','push','']:
            for mode in ['normal','drain','destroy']:
                expression=storage['if'].replace('&&',' and ').replace('env.APPLY_MODE',repr(mode)).replace('github.event_name',repr(event))
                for joint in ['true','']:
                    allowed=eval(expression.replace('steps.preflight.outputs.joint',repr(joint)),{'__builtins__':{}},{})
                    self.assertEqual(allowed,event!='workflow_dispatch' and mode!='destroy' and not joint,(event,mode,joint))
        self.assertNotIn('always()',doc['jobs']['trigger-ansible']['if'])
        self.assertEqual(job['outputs']['drained_nodes'], '${{ steps.joint.outputs.drained_nodes || steps.apply.outputs.drained_nodes }}')
        dispatch=doc['jobs']['trigger-ansible']
        payload=dispatch['steps'][0]['with']['client-payload']
        self.assertEqual(json.loads(payload.replace('${{ needs.apply.outputs.drained_nodes }}', '["worker"]')),
                         {'drained_nodes':['worker']})
        for result in ['success','failure','cancelled','skipped']:
            for changed in ['true','false']:
                condition=dispatch['if'].replace('!cancelled()','True').replace('&&',' and ')
                condition=condition.replace('needs.apply.result',repr(result)).replace('needs.apply.outputs.has_changes',repr(changed))
                self.assertEqual(eval(condition,{'__builtins__':{}},{}),result=='success' and changed=='true')

    def run_plan_step(self,tmp,plan,code):
        """The real `Create Terraform plan` script under sh -e, with a fake terraform and apk and the real scripts."""
        import yaml
        steps=yaml.safe_load((ROOT/'.github/workflows/validate-and-plan.yml').read_text())['jobs']['validate-and-plan']['steps']
        self.assertNotIn('Check for VM updates that strip Proxmox CSI wwn',[x.get('name') for x in steps])
        script=next(x for x in steps if x.get('name')=='Create Terraform plan')['run']
        bin=tmp/'bin';bin.mkdir();(tmp/'scripts').symlink_to(ROOT/'scripts')
        (bin/'terraform').write_text('#!/bin/sh\necho "$*" >> calls\n'
                                     'case "$1" in plan) echo planned; exit %d;; show) cat fixture.json;; esac\n'%code)
        (bin/'apk').write_text('#!/bin/sh\nexit 0\n')
        for f in bin.iterdir():f.chmod(0o755)
        (tmp/'fixture.json').write_text(json.dumps(plan))
        # bpg_env.sh exits 1 without an SSH key; the step reports the gate through $GITHUB_OUTPUT.
        env={**os.environ,'PATH':str(bin)+os.pathsep+os.environ['PATH'],'GITHUB_OUTPUT':str(tmp/'github_output'),
             'TF_VAR_ssh_pub_key':'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA offline-fixture'}
        for key in [k for k in env if k.startswith(('PM_','PROXMOX_VE_'))]:env.pop(key)
        result=subprocess.run(['sh','-e','-c',script],cwd=tmp,env=env,text=True,capture_output=True)
        log=(tmp/'plan.log').read_text()
        self.assertEqual(subprocess.run(['base64','-d',str(tmp/'plan.log.b64')],capture_output=True,text=True,check=True).stdout,log)
        output=(tmp/'github_output').read_text() if (tmp/'github_output').exists() else ''
        return result,(tmp/'calls').read_text(),log,output

    def plan_step(self):
        import yaml
        doc=yaml.safe_load((ROOT/'.github/workflows/validate-and-plan.yml').read_text())
        steps=doc['jobs']['validate-and-plan']['steps']
        return doc,steps,next(x for x in steps if x.get('name')=='Create Terraform plan')

    def test_plan_step_runs_the_guard(self):
        adoption_drift={'resource_changes':[vm(K3S_MASTER,['update'],importing=True,disk=[{'interface':'virtio0','datastore_id':'vm-pool','size':95}])]}
        for code,plan,gate in [(1,{'resource_changes':[]},None),(2,{'resource_changes':[]},'0'),(2,adoption_drift,'1')]:
            with self.subTest(code=code,gate=gate),tempfile.TemporaryDirectory() as tmp:
                result,calls,log,output=self.run_plan_step(Path(tmp),plan,code)
                if code==1:
                    self.assertNotEqual(result.returncode,0)
                    self.assertNotIn('show',calls)
                    continue
                # A failing gate does not end this step: the upload is skipped and a later step fails the job.
                self.assertEqual(result.returncode,0,result.stderr)
                self.assertIn('show -json plan.tfplan',calls)
                self.assertIn('gate=%s'%gate,output.splitlines())
                self.assertIn('Adoption gate: OK' if gate=='0' else 'ADOPTION GATE: ',log)
                self.assertFalse((Path(tmp)/'plan.json').exists())

    def test_plan_comment_runs_the_replace_guard(self):
        _,steps,step=self.plan_step()
        script=step['run']
        guard=script.index('python3 scripts/k3s_replace_guard.py < plan.json')
        self.assertLess(script.index('terraform show -json plan.tfplan > plan.json'),guard)
        self.assertLess(guard,script.rindex('base64 plan.log > plan.log.b64'))
        # plan.json holds prior state (cloud-init secrets) on a persistent self-hosted workspace.
        cleanup=next(x for x in steps if x.get('name')=='Remove saved plan from the runner workspace')
        self.assertIn('plan.json',cleanup['run'].split())
        for plan,expect in [(K3S_REPLACE,'NOTICE: this plan replaces k3s VMs ('+K3S_WORKER+')'),({'resource_changes':[]},'No k3s VM replaces.')]:
            with self.subTest(expect=expect),tempfile.TemporaryDirectory() as tmp:
                result,_,log,_=self.run_plan_step(Path(tmp),plan,2)
                self.assertEqual(result.returncode,0,result.stderr)
                self.assertIn(expect,log)
                self.assertFalse((Path(tmp)/'plan.json').exists())
        # A refusal or a guard crash sets the gate: the saved plan leaves S3, the log is posted and a later step fails the job.
        master_only={'resource_changes':[vm(K3S_MASTER,['delete','create']),vm(K3S_WORKER,['no-op'])]}
        crash={'resource_changes':[{'address':K3S_WORKER,'type':'proxmox_virtual_environment_vm'}]}
        for plan,expect in [(master_only,'REFUSED: this plan creates a control-plane VM'),(crash,None)]:
            with self.subTest(expect=expect),tempfile.TemporaryDirectory() as tmp:
                result,_,log,output=self.run_plan_step(Path(tmp),plan,2)
                self.assertEqual(result.returncode,0,result.stderr)
                self.assertIn('gate=1',output.splitlines())
                if expect:self.assertIn(expect,log)
                self.assertFalse((Path(tmp)/'plan.json').exists())

    def workflows(self):
        import yaml
        return {name:yaml.safe_load((ROOT/'.github/workflows'/name).read_text()) for name in ('validate-and-plan.yml','apply.yml','drift.yml')}

    def test_no_workflow_names_the_wwn_guard(self):
        for workflow in (ROOT/'.github/workflows').glob('*.y*ml'):
            for word in ['csi_wwn_guard','ACCEPT_CSI_WWN_LOSS','accept_csi_wwn_loss']:
                self.assertFalse(word in workflow.read_text(),workflow.name+' names '+word)

    def test_pr_body_never_reaches_a_run_script(self):
        # The body is attacker-controlled text: only env mappings may carry it, never a run script.
        import yaml
        for workflow in (ROOT/'.github/workflows').glob('*.y*ml'):
            for job in yaml.safe_load(workflow.read_text())['jobs'].values():
                for step in job.get('steps',[]):self.assertNotIn('pull_request.body',step.get('run',''),workflow.name)

    def test_k3s_terraform_steps_source_bpg_env(self):
        docs=self.workflows()
        def step(workflow,match):
            found=[s for j in docs[workflow]['jobs'].values() for s in j.get('steps',[]) if match(s.get('name',''))]
            self.assertEqual(len(found),1,(workflow,found));return found[0]['run']
        for workflow,match,command,alpine in [
                ('validate-and-plan.yml',lambda n:n=='Create Terraform plan','terraform plan',True),
                ('drift.yml',lambda n:n=='Check for drift','terraform plan',True),
                ('apply.yml',lambda n:n.startswith('Acquire ownership'),'scripts/maintenance_apply.py',False)]:
            with self.subTest(workflow=workflow):
                script=step(workflow,match)
                source=script.index('. scripts/bpg_env.sh')
                self.assertLess(source,script.index(command))
                # bpg_env.sh needs python3, which the Alpine terraform image lacks.
                if alpine:self.assertLess(script.index('apk add --no-cache python3'),source)

    def test_plan_step_gates_the_saved_plan(self):
        doc,steps,step=self.plan_step()
        script=step['run'];names=[x.get('name','') for x in steps]
        self.assertEqual(step.get('id'),'plan')
        # Busybox sh: no pipefail and no PIPESTATUS.
        for word in ['PIPESTATUS','pipefail']:self.assertNotIn(word,script)
        self.assertIn('python3 scripts/adoption_gate.py --root . < plan.json',script)
        output=[n for n,line in enumerate(script.splitlines()) if 'gate=' in line and 'GITHUB_OUTPUT' in line]
        self.assertEqual(len(output),1,script)
        self.assertLess(output[0],max(n for n,line in enumerate(script.splitlines()) if line.strip()=='base64 plan.log > plan.log.b64'))
        condition=lambda name:' '.join(str(steps[names.index(name)].get('if','')).split())
        self.assertEqual(condition('Upload Terraform plan and exitcode to S3'),"steps.plan.outputs.gate == '0'")
        remove='Remove the k3s plan from S3 after a failed adoption gate'
        self.assertEqual(condition(remove),"steps.plan.outputs.gate != '0'")
        aws=next(n for n in names if n.startswith('Install AWS CLI and bash'))
        self.assertLess(names.index(aws),names.index(remove))
        text=json.dumps(steps[names.index(remove)])
        for word in ['aws s3 rm','plan.tfplan','plan.exitcode']:self.assertIn(word,text)
        fail='Fail on the adoption gate'
        self.assertEqual(condition(fail),"steps.plan.outputs.gate != '0'")
        self.assertEqual(steps[names.index(fail)]['run'].strip(),'exit 1')
        self.assertLess(names.index('Upload plan log artifact'),names.index(fail))
        self.assertEqual(names.index(fail)+1,names.index('Remove saved plan from the runner workspace'))
        self.assertIn('!cancelled()',str(doc['jobs']['comment'].get('if','')))
        cleanup=steps[names.index('Remove saved plan from the runner workspace')]['run'].split()
        for path in ['plan.json','gate.log']:self.assertIn(path,cleanup)

    def test_terraform_versions_are_one(self):
        # A lone bump leaves the plan image and the apply binary apart; terraform refuses a saved plan another version made.
        versions=[]
        for workflow,doc in self.workflows().items():
            for name,job in doc['jobs'].items():
                image=job.get('container',{})
                image=image.get('image','') if isinstance(image,dict) else image
                if str(image).startswith('hashicorp/terraform'):
                    versions.append((workflow,name,image.partition(':')[2] or 'latest'))
                for step in job.get('steps',[]):
                    if str(step.get('uses','')).startswith('hashicorp/setup-terraform'):
                        versions.append((workflow,name,str((step.get('with') or {}).get('terraform_version','unpinned')).lstrip('v')))
        self.assertGreaterEqual(len(versions),4,versions)
        self.assertEqual(len({v for _,_,v in versions}),1,versions)

    def test_maintenance_tests_run_the_adoption_gate_tests(self):
        jobs=self.workflows()['validate-and-plan.yml']['jobs']
        self.assertIn('python3 scripts/tests/test-adoption-gate.py',[s.get('run') for s in jobs['maintenance-tests']['steps']])

    def test_lock_helper_comes_from_ansible_main(self):
        # Same helper as ansible's deploy/storage workflows: ansible main, never this run's or a feature branch's copy.
        import yaml
        helpers=[(w.name,s['with']) for w in (ROOT/'.github/workflows').glob('*.y*ml')
                 for j in yaml.safe_load(w.read_text())['jobs'].values() for s in j.get('steps',[])
                 if s.get('with',{}).get('path')=='maintenance-helper']
        self.assertEqual(sorted(n for n,_ in helpers),['apply.yml','validate-and-plan.yml'])
        for name,w in helpers:
            self.assertEqual((w['repository'],w['ref'],w['persist-credentials']),('Starktastic-Homelab/ansible','main',False),name)

if __name__=='__main__':unittest.main(verbosity=2)
