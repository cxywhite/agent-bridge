"""Synthetic resources and metadata only, never inspect the test host."""
import json
import time
from unittest import TestCase
from unittest.mock import patch

from agent_bridge.protocol.core import Fault, new_bytes
from agent_bridge.scheduler import resources, inventory, inspection
from support import fixture


def resource_files():
    return {'/proc/meminfo':'MemAvailable: 10000000 kB\nMemTotal: 12000000 kB',
            '/proc/self/cgroup':'0::/child',
            '/proc/self/mountinfo':'1 0 0:1 / /sys/fs/cgroup rw - cgroup2 cgroup rw',
            '/sys/fs/cgroup/child/memory.max':str(2**30),
            '/sys/fs/cgroup/child/memory.current':'0',
            '/sys/fs/cgroup/child/memory.high':'max',
            '/sys/fs/cgroup/memory.max':str(2**31),
            '/sys/fs/cgroup/memory.current':str(2**31-2**28),
            '/sys/fs/cgroup/memory.high':'max',
            '/sys/fs/cgroup/child/cpu.max':'max 100000',
            '/sys/fs/cgroup/cpu.max':'150000 100000'}


def fake_read(files):
    def read(path):
        if path not in files:
            raise FileNotFoundError()
        return files[path]
    return read


class ResourceTests(TestCase):
    def test_supervisor_pressure_identity_and_expiry(self):
        now = int(time.time())
        identity = "a"*64
        scope = dict(schema="bridge-host-scope/1", identity=identity, observed_at=now,
                     valid_until=now+60, levels=2, version=2, finite=False, memory_bytes=2**33)
        facts = resources.observe(fake_read(resource_files()), 4)
        facts.update(memory=dict(state="unlimited_visible",available_bytes=None),host_available_bytes=2**34)
        task = dict(memory_mib=4096, cpu_cores=1)
        supervisor = resources.Supervisor(scope, identity)
        self.assertTrue(supervisor.allows(task, facts))
        self.assertFalse(supervisor.allows(dict(task, cpu_cores=2), facts))
        for bad in [None,dict(scope,identity="b"*64),dict(scope,finite=True),
                    dict(scope,observed_at=now+3),dict(scope,valid_until=now)]:
            self.assertFalse(resources.Supervisor(bad, identity).allows(task,facts))
        self.assertFalse(supervisor.allows(task,dict(facts,host_available_bytes=2**34-1)))
        self.assertFalse(supervisor.allows(task,dict(facts,memory=dict(facts["memory"],high_remaining_bytes=1))))
        with patch.object(resources.time,"time",return_value=now+10):
            self.assertFalse(supervisor.allows(task,dict(facts,observed_at=now+10)))
        facts["memory"].update(state="finite",available_bytes=2**30)
        self.assertFalse(supervisor.allows(task,facts))
        self.assertEqual(supervisor.report(facts)["eligible_mib"],512)

    def test_reviewed_budget_is_bound_fresh_and_does_not_lift_visible_limit(self):
        facts=resources.observe(fake_read(resource_files()),4)
        receipt=dict(schema='bridge-maintenance-budget/1',identity='synthetic-container',
                     observed_at=int(time.time()),valid_until=int(time.time())+30,
                     memory_bytes=2**30,cpu_cores=2)
        request=dict(memory_mib=64)
        self.assertFalse(resources.admits(request,facts,maintenance=receipt,identity='other'))
        self.assertFalse(resources.admits(dict(memory_mib=512),facts,maintenance=receipt,identity='synthetic-container'))
        facts['memory']=dict(state='unlimited_visible',available_bytes=None)
        self.assertTrue(resources.admits(request,facts,maintenance=receipt,identity='synthetic-container'))
        stale=dict(receipt,observed_at=receipt['observed_at']-10)
        self.assertFalse(resources.admits(request,facts,maintenance=stale,identity='synthetic-container'))

    def test_hybrid_hierarchy_prefers_assigned_controller(self):
        entries=resources.mounts('1 0 0:1 / /unified rw - cgroup2 cgroup rw\n2 0 0:2 / /legacy rw - cgroup cgroup rw,memory')
        files={'/legacy/memory.limit_in_bytes':'1000','/legacy/memory.usage_in_bytes':'10'}
        row=resources.memory(entries,'0::/\n2:memory:/',fake_read(files))
        self.assertEqual(row['available_bytes'],990)

    def test_permission_and_parent_usage_above_limit(self):
        files=resource_files()
        files['/sys/fs/cgroup/memory.current']=str(2**32)
        self.assertEqual(resources.observe(fake_read(files),4)['memory']['available_bytes'],0)
        def blocked(path):
            if path.endswith('memory.max'):
                raise PermissionError()
            return fake_read(files)(path)
        self.assertEqual(resources.observe(blocked,4)['memory']['reason'],'access_denied')

    def test_child_and_ancestor_headroom_and_cpu(self):
        facts = resources.observe(fake_read(resource_files()), 4)
        self.assertEqual(facts['memory']['available_bytes'], 2**28)
        self.assertEqual(facts['cpu']['available_cores'], 1.5)
        self.assertTrue(resources.admits(dict(memory_mib=64), facts))
        self.assertFalse(resources.admits(dict(memory_mib=256), facts))
        facts["memory"]["high_remaining_bytes"] = 1
        self.assertFalse(resources.admits(dict(memory_mib=64), facts))

    def test_missing_max_and_expiry_are_distinct(self):
        files = resource_files()
        files['/sys/fs/cgroup/child/memory.max'] = 'max'
        facts = resources.observe(fake_read(files), 4)
        self.assertEqual(facts['memory']['available_bytes'], 2**28)
        facts['observed_at'] -= 6
        self.assertFalse(resources.admits(dict(memory_mib=1), facts))
        files.pop('/sys/fs/cgroup/memory.max')
        facts = resources.observe(fake_read(files), 4)
        self.assertEqual(facts['memory']['state'], 'unknown')
        self.assertFalse(resources.admits(dict(memory_mib=1), facts))

    def test_unlimited_visible_is_not_infinite_budget(self):
        files = resource_files()
        for key in list(files):
            if key.endswith('memory.max'):
                files[key] = 'max'
        facts = resources.observe(fake_read(files), 4)
        self.assertEqual(facts['memory']['state'], 'unlimited_visible')
        self.assertFalse(resources.admits(dict(memory_mib=1), facts))

    def test_v1_and_escaped_nested_mount(self):
        entries = resources.mounts('1 0 0:1 /group /sys/mem rw - cgroup cgroup rw,memory\n2 0 0:2 / /mnt/a\\040b rw - nfs4 private:/share rw')
        files = {'/sys/mem/memory.limit_in_bytes':'1024', '/sys/mem/memory.usage_in_bytes':'100'}
        row = resources.memory(entries, '1:memory:/group', fake_read(files))
        self.assertEqual(row['available_bytes'], 924)
        mounted = resources.storage('/mnt/a b/model', entries)
        self.assertTrue(mounted['shared'])
        self.assertNotIn('private', json.dumps(mounted))
        self.assertEqual(mounted['medium'], 'unknown')

    def test_bad_resource_output_never_authorizes(self):
        for value in ('-1', 'broken', '9'*25):
            files = resource_files()
            files['/sys/fs/cgroup/child/memory.max'] = value
            facts = resources.observe(fake_read(files), 4)
            self.assertFalse(resources.admits(dict(memory_mib=1), facts))


def tensor_file(root, name='model.safetensors', tensor='weight', offsets=None, dtype='F32'):
    obj = {tensor:dict(dtype=dtype, shape=[1], data_offsets=offsets or [0,4])}
    header = json.dumps(obj).encode()
    new_bytes(root/name, len(header).to_bytes(8,'little')+header+b'\0'*4)


class InventoryTests(TestCase):
    def test_loader_multiple_shards_metadata_drift_and_read_budget(self):
        root = fixture()
        tensor_file(root,'a.safetensors','one')
        tensor_file(root,'b.safetensors','two')
        new_bytes(root/'config.json', b'{}')
        new_bytes(root/'model.safetensors.index.json',b'{"weight_map":{"one":"a.safetensors","two":"b.safetensors"}}')
        prepared = inventory.scan(root,headers=True,scope='first')['preparation']
        scope = ['first']
        loader = inventory.Loader(root,prepared,lambda: scope[0])
        result = loader.dry_run(inventory.Reader())
        self.assertEqual(result['opened'],2)
        self.assertFalse(result['content_verified'] or result['model_loaded'])
        with self.assertRaisesRegex(Fault,'read_limit'):
            loader.dry_run(inventory.Reader(max_bytes=2))
        with self.assertRaisesRegex(Fault,'shard_reference'):
            with loader.open('unlisted.safetensors'):
                self.fail()
        scope[0] = 'other'
        with self.assertRaisesRegex(Fault,'preparation_scope'):
            loader.verify()
        scope[0] = 'first'
        with self.assertRaisesRegex(Fault,'model_shard_changed'):
            with loader.open('b.safetensors'):
                with (root/'b.safetensors').open('ab') as out:
                    out.write(b'more')
        with self.assertRaisesRegex(Fault,'model_shard_changed'):
            loader.verify()
        with (root/'config.json').open('ab') as out:
            out.write(b' ')
        with self.assertRaisesRegex(Fault,'model_metadata_changed'):
            loader.verify()

    def test_duplicate_tensors_and_header_truncation(self):
        root=fixture()
        tensor_file(root,'a.safetensors')
        tensor_file(root,'b.safetensors')
        new_bytes(root/'model.safetensors.index.json',b'{"weight_map":{"weight":"a.safetensors","other":"b.safetensors"}}')
        self.assertEqual(inventory.scan(root,headers=True)['checks'][-1]['reason'],'duplicate_tensor')
        short=fixture()
        new_bytes(short/'model.safetensors',b'ab')
        self.assertEqual(inventory.scan(short,headers=True)['checks'][-1]['reason'],'header_truncated')

    def test_prepared_metadata_recheck_skips_weight_reads(self):
        root = fixture()
        tensor_file(root)
        new_bytes(root/'config.json',b'{}')
        row = inventory.scan(root,headers=True)
        proof = row['preparation']
        self.assertEqual(inventory.recheck(root,proof)['bytes_read'],2)
        self.assertTrue(inventory.check_opened('model.safetensors',(root/'model.safetensors').stat(),proof))
        other = fixture()
        with self.assertRaises(Fault):
            inventory.recheck(other,proof)
        changed = dict(proof,observed_at=0)
        with self.assertRaises(Fault):
            inventory.recheck(root,changed)

    def test_single_file_layout_is_not_content_verification(self):
        root = fixture()
        tensor_file(root)
        new_bytes(root/'config.json', b'{}')
        row = inventory.scan(root, headers=True)
        self.assertEqual(row['checks'][-1]['state'], 'passed')
        self.assertFalse(row['weights_verified'] or row['model_loaded'])
        self.assertLess(row['bytes_read'], row['shard_bytes']+20)

    def test_index_mapping_must_match_header(self):
        root = fixture()
        tensor_file(root, 'part.safetensors')
        new_bytes(root/'model.safetensors.index.json', b'{"weight_map":{"other":"part.safetensors"}}')
        row = inventory.scan(root, headers=True)
        self.assertEqual(row['checks'][-1]['reason'], 'tensor_index_mismatch')

    def test_missing_empty_duplicate_and_traversal(self):
        for raw, reason in [(b'{"weight_map":{"w":"absent.safetensors"}}','file_missing'),
                            (b'{"weight_map":{"w":"../escape.safetensors"}}','invalid_relative_name'),
                            (b'{"weight_map":{},"weight_map":{}}','duplicate_json_key')]:
            root = fixture()
            new_bytes(root/'model.safetensors.index.json', raw)
            self.assertEqual(inventory.scan(root)['checks'][-1]['reason'], reason)
        root = fixture()
        new_bytes(root/'model.safetensors', b'')
        self.assertEqual(inventory.scan(root)['checks'][-1]['reason'], 'shard_empty_or_invalid')

    def test_header_bounds_and_unknown_dtype(self):
        for offsets, dtype, code in [([1,5], 'F32','invalid_tensor_layout'), ([0,4],'NEW','unsupported_dtype')]:
            root = fixture()
            tensor_file(root, offsets=offsets, dtype=dtype)
            self.assertEqual(inventory.scan(root,headers=True)['checks'][-1]['reason'], code)
        root = fixture()
        tensor_file(root)
        row = inventory.scan(root,headers=True,max_bytes=8)
        self.assertEqual(row['checks'][-1]['state'], 'partial')


class GPUProbeTests(TestCase):
    def test_driver_policy_timeout_and_empty(self):
        for code, err, expected in [(9,b'private','driver_unavailable'), (1,b'gpu_administration_requires_trusted_maintenance','policy_blocked'), (0,b'','gpu_observation_unverified')]:
            row = inspection.gpu_sample(lambda:(code,b'',err))
            self.assertEqual(row['reason'],expected)
            self.assertIsNone(row['devices'])
            self.assertNotIn('private',json.dumps(row))
        def timeout():
            raise TimeoutError()
        self.assertEqual(inspection.gpu_sample(timeout)['reason'],'timeout')

    def test_valid_sample_no_process_data_or_uuid(self):
        raw=b'0, GPU-00000000-0000-4000-8000-000000000001, 80000, 1, 79999, 0\n'
        row = inspection.gpu_sample(lambda:(0,raw,b''))
        self.assertEqual(row['state'],'observed')
        self.assertNotIn('GPU-',json.dumps(row))
        self.assertFalse(row['reservation'])
        self.assertEqual(inspection.gpu_sample(lambda:(0,raw+raw,b''))['state'],'unavailable')
