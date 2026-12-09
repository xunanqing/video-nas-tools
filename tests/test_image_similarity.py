import hashlib
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PIL import Image
from app import config, image_tool as images, image_similarity as similarity, image_metadata


class SimilarityTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.base=Path(self.temp.name).resolve();self.root=self.base/'photos';self.root.mkdir()
        stack=ExitStack();self.addCleanup(stack.close)
        for module,key,value in [(config,'SETTINGS_FILE',self.base/'settings.json'),(images,'DB_FILE',self.base/'library.sqlite3'),(images,'BASE',self.base/'cache')]:
            stack.enter_context(patch.object(module,key,value))
        config.save_settings({'image_root':str(self.root)})
        for name,date in [('z_first.jpg','2024:01:02 12:00:00'),('a_second.png','2024:01:02 12:00:10'),('third.jpg','2024:01:03 12:00:00')]:
            exif=Image.Exif();exif[306]=date
            Image.new('RGB',(60,40),'teal').save(self.root/name,exif=exif)
        self.before={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in self.root.iterdir()}

    def scan(self):
        vectors={'z_first.jpg':np.array([1.,0.]),'a_second.png':np.array([.999,.01]),'third.jpg':np.array([0.,1.])}
        with patch.object(similarity,'status',return_value={'ready':True,'engine':'dinov2'}),patch.object(similarity,'vector',side_effect=lambda p,*args:vectors[p.name]):
            job=images.new_job(self.root,'scan');similarity.scan(self.root,job,'',True)
        return images.get_record(job['similarity_id'],self.root)

    def test_similarity_groups_are_chronological_read_only_and_persistent(self):
        record=self.scan()
        self.assertEqual([g['paths'] for g in record['groups']],[['z_first.jpg','a_second.png'],['third.jpg']])
        self.assertEqual(record['groups'][0]['name'],'z_first')
        self.assertEqual(self.before,{p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in self.root.iterdir()})
        restored=similarity.results(self.root,images.library(self.root)['items'])
        self.assertEqual(restored['groups'][0]['state'],'proposed')
        self.assertEqual(restored['id'],record['id'],'Updating group state must preserve the latest scan ordering')
        self.assertEqual(images.records(self.root,'jobs')[0]['kind'],'scan')
        images.recover_jobs()
        self.assertEqual(images.get_record(record['id'],self.root)['groups'],record['groups'])

    def test_chain_cannot_merge_different_endpoints(self):
        def direction(degree):return np.array([np.cos(np.deg2rad(degree)),np.sin(np.deg2rad(degree))])
        a,b,c=direction(0),direction(25),direction(50)
        center=(a+b)/np.linalg.norm(a+b)
        self.assertIsNone(similarity.choose_group(c,np.array([a]),np.array([center]),.88)[0])
        self.assertEqual(similarity.choose_group(b,np.array([a]),np.array([a]),.88)[0],0)

    def test_scale_scan_records_rule_and_anchor_without_touching_images(self):
        value=np.eye(60,dtype=np.float32)[:17]
        head=np.eye(60,dtype=np.float32)[17:34].copy()
        head[0]=.65*value[0]+np.sqrt(1-.65**2)*head[0]
        windows=np.tile(value[0],(11,1));neutral=np.tile(np.eye(60)[55],(11,1))
        parameters={**similarity.similarity_settings.defaults(),'grid_size':4,'scan_limit':2,'threshold':.99,
                    'scale_priority':True,'scale_threshold':.9,'scale_global_min':.6,'scale_min_gain':.05}
        with patch.object(similarity,'status',return_value={'ready':True,'engine':'dinov2'}),\
             patch.object(similarity,'vector',side_effect=lambda p,*args:head if p.name=='z_first.jpg' else value),\
             patch.object(similarity.image_scale,'descriptor',side_effect=lambda p,*args:windows if p.name=='z_first.jpg' else neutral):
            job=images.new_job(self.root,'scan');similarity.scan(self.root,job,'',True,parameters=parameters)
        record=images.get_record(job['similarity_id'],self.root)
        self.assertEqual(len(record['groups']),1)
        self.assertEqual(record['scale_algorithm'],similarity.image_scale.VERSION)
        evidence=record['groups'][0]['matches']['a_second.png']
        self.assertEqual(evidence['rule'],'scale');self.assertEqual(evidence['reference'],'z_first.jpg')
        self.assertEqual(self.before,{p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in self.root.iterdir()})

    @unittest.skipUnless(image_metadata.status()['ready'],'ExifTool integration')
    def test_confirmation_delta_only_checks_changed_files_and_rejects_undone_plan(self):
        record=self.scan()
        group=record['groups'][0]
        plan=similarity.batch_plan(self.root,record['id'],[group['id']])
        job=images.new_job(self.root,'organize')
        images.execute(self.root,plan,job)
        touched=[];fingerprint=images.fingerprint
        def observed(path):
            touched.append(Path(path).name)
            return fingerprint(path)
        with patch.object(images,'library',side_effect=AssertionError('No directory walk')),patch.object(images,'fingerprint',side_effect=observed):
            delta=similarity.confirmation_changes(self.root,job['id'],list(self.before))
        destinations={item['destination'] for item in plan['items']}
        self.assertEqual(set(touched),destinations)
        self.assertNotIn('third.jpg',touched)
        self.assertEqual(set(delta['removed']),set(group['paths']))
        self.assertEqual({item['path'] for item in delta['items']},destinations)
        states={g['id']:g['state'] for g in delta['similarity']['groups']}
        self.assertEqual(states[group['id']],'confirmed')
        self.assertEqual(states[record['groups'][1]['id']],'proposed')
        images.undo(self.root,images.get_record(plan['id'],self.root),images.new_job(self.root,'undo'))
        with self.assertRaises(ValueError):similarity.confirmation_changes(self.root,job['id'],list(self.before))

    @unittest.skipUnless(image_metadata.status()['ready'],'ExifTool integration')
    def test_batch_confirm_retains_separate_names_and_undo_restores_all_groups(self):
        record=self.scan()
        # Automatic multi-image and automatic singleton are both confirmable.
        record['groups'][0]['matches']['a_second.png']={'rule':'offset','previous':'z_first.jpg'}
        images.save_record(record)
        ids=[g['id'] for g in record['groups']]
        with patch.object(images,'library',side_effect=AssertionError('No full directory traversal')),patch.object(images,'selected_index',wraps=images.selected_index) as lookup:
            plan=similarity.batch_plan(self.root,record['id'],ids)
        self.assertEqual(lookup.call_count,1,'A multi-group plan indexes only selected paths once')
        self.assertEqual(plan['groups'],2)
        self.assertEqual([p['destination'] for p in plan['items']],['z_first_00001.jpg','z_first_00002.png','third.jpg'])
        self.assertEqual(plan['renamed_count'],2)
        images.execute(self.root,plan,images.new_job(self.root,'organize'))
        result=similarity.results(self.root,images.library(self.root)['items'])
        self.assertTrue(all(g['state']=='confirmed' and g['plan_id']==plan['id'] for g in result['groups']))
        self.assertEqual(result['groups'][0]['matches']['z_first_00002.png']['previous'],'z_first_00001.jpg')
        with self.assertRaisesRegex(ValueError,'均已确认'):similarity.batch_plan(self.root,record['id'],ids)
        images.undo(self.root,images.get_record(plan['id'],self.root),images.new_job(self.root,'undo'))
        self.assertEqual(self.before,{p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in self.root.iterdir() if p.is_file()})
        result=similarity.results(self.root,images.library(self.root)['items'])
        self.assertTrue(all(g['state']=='proposed' for g in result['groups']))
        self.assertEqual(result['groups'][0]['matches']['a_second.png']['previous'],'z_first.jpg')

    def test_batch_rejects_nonmanual_stale_or_duplicate_groups_before_file_changes(self):
        record=self.scan();ids=[g['id'] for g in record['groups']]
        record['groups'][1]['method']='unscanned';images.save_record(record)
        with self.assertRaisesRegex(ValueError,'自动组'):similarity.batch_plan(self.root,record['id'],ids)
        for group in record['groups']:group['method']='manual'
        images.save_record(record)
        with self.assertRaisesRegex(ValueError,'不重复'):similarity.batch_plan(self.root,record['id'],[ids[0],ids[0]])
        (self.root/'third.jpg').write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError,'已变化'):similarity.batch_plan(self.root,record['id'],ids)
        self.assertFalse((self.root/'z_first_00001.jpg').exists())
        self.assertEqual(images.records(self.root,'plan'),[])

    def test_batch_cross_group_destination_collision_is_preflighted(self):
        record=self.scan()
        for name in ['a.jpg','b.png','a.png','c.png']:Image.new('RGB',(40,40),'coral').save(self.root/name)
        record['groups']=[]
        for gid,paths in [('one',['a.jpg','b.png']),('two',['a.png','c.png'])]:
            record['groups'].append(dict(id=gid,name=gid,first=paths[0],paths=paths,fingerprints={p:images.fingerprint(self.root/p) for p in paths},method='manual',state='proposed',date='2024-01-02T12:00:00'))
        images.save_record(record)
        with self.assertRaisesRegex(ValueError,'冲突'):similarity.batch_plan(self.root,record['id'],['one','two'])
        self.assertEqual(images.records(self.root,'plan'),[])
        self.assertFalse((self.root/'a_00002.png').exists())

    def test_scan_rebuilds_all_automatic_groups_and_limits_only_new_files(self):
        similarity.similarity_settings.save({**similarity.similarity_settings.defaults(),"scan_limit":200})
        items=[]
        for i in range(220):
            path=self.root/f'next_{i:03}.jpg';path.write_bytes(b'test')
            items.append({'path':path.name,'name':path.name,'date':'2024-01-02T12:00:00','fingerprint':images.fingerprint(path)})
        def group(gid,indices,method,state):
            members=[items[i] for i in indices]
            return dict(id=gid,name=members[0]['name'],first=members[0]['path'],paths=[p['path'] for p in members],fingerprints={p['path']:p['fingerprint'] for p in members},method=method,state=state,date=members[0]['date'])
        record=dict(id='prior-batch',kind='similarity',root=str(self.root),engine='dinov2',threshold=.5,state='done',created_at=1,
                    groups=[group('manual',range(10),'manual','proposed'),group('confirmed',range(10,15),'similarity','confirmed'),group('automatic',[15,219],'similarity','proposed')])
        images.save_record(record)
        with patch.object(images,'library',return_value={'items':items,'errors':[]}),patch.object(similarity,'status',return_value={'ready':True,'engine':'dinov2'}),patch.object(similarity,'vector',return_value=np.array([1.,0.])) as model:
            job=images.new_job(self.root,'scan');similarity.scan(self.root,job,'',True)
            self.assertEqual(model.call_count,202)
            self.assertEqual([call.args[0].name for call in model.call_args_list],[p['path'] for p in items[15:216]]+[items[219]['path']])
            self.assertEqual((job['skipped_count'],job['total'],job['remaining_count']),(15,202,3))
            current=images.get_record(job['similarity_id'],self.root)
            members=[p for g in current['groups'] for p in g['paths']]
            self.assertEqual(len(members),len(set(members)))
            self.assertIn(items[219]['path'],members,'Unselected prior result must survive')
            self.assertEqual((job['automatic_rescan_count'],job['new_scan_count']),(2,200))
            self.assertNotIn('automatic',[g['id'] for g in current['groups']],'Old automatic group must be recomputed')
            self.assertEqual(len({g['id'] for g in current['groups']}),len(current['groups']))
            generated=next(g for g in current['groups'] if len(g['paths'])==202)
            generated['method']='manual';images.save_record(current)
            model.reset_mock()
            job=images.new_job(self.root,'scan');similarity.scan(self.root,job,'',True)
            self.assertEqual([call.args[0].name for call in model.call_args_list],[p['path'] for p in items[216:219]])
            self.assertEqual((job['skipped_count'],job['total'],job['remaining_count']),(217,3,0))
            current=images.get_record(job['similarity_id'],self.root)
            for entry in current['groups']:entry['method']='manual';entry['state']='proposed'
            images.save_record(current);model.reset_mock()
            job=images.new_job(self.root,'scan');similarity.scan(self.root,job,'',True)
            self.assertEqual(job['state'],'done');self.assertEqual(job['total'],0);model.assert_not_called()
            self.assertTrue(all((self.root/p['path']).read_bytes()==b'test' for p in items))

    def test_click_scan_rebuilds_prior_automatic_groups_even_above_limit(self):
        old=self.scan()
        self.assertEqual(sorted(len(g['paths']) for g in old['groups']),[1,2])
        from app import image_similarity_settings as settings
        settings.save({**settings.defaults(),'scan_limit':1})
        vectors={'z_first.jpg':np.array([1.,0.,0.]),'a_second.png':np.array([0.,1.,0.]),'third.jpg':np.array([0.,0.,1.])}
        with patch.object(similarity,'status',return_value={'ready':True,'engine':'dinov2'}),patch.object(similarity,'vector',side_effect=lambda path,*args:vectors[path.name]) as model:
            job=images.new_job(self.root,'scan');similarity.scan(self.root,job,'',True)
        current=images.get_record(job['similarity_id'],self.root)
        self.assertEqual(model.call_count,3)
        self.assertEqual((job['automatic_rescan_count'],job['new_scan_count']),(3,0))
        self.assertEqual([len(g['paths']) for g in current['groups']],[1,1,1])
        self.assertEqual(current['rule_version'],similarity.image_matching.VERSION)

    def test_grid_descriptors_flow_through_scan_and_persist_algorithm(self):
        first = np.eye(20, dtype=np.float32)[:10]
        moved = first.copy(); moved[1:] = np.roll(first[1:], 3, axis=0)
        different = np.eye(20, dtype=np.float32)[10:20]
        values = {'z_first.jpg': first, 'a_second.png': moved, 'third.jpg': different}
        with patch.object(similarity, 'status', return_value={'ready':True,'engine':'dinov2'}), patch.object(similarity,'vector',side_effect=lambda p,*args:values[p.name]):
            job = images.new_job(self.root,'scan'); similarity.scan(self.root,job,'',True,threshold=.8)
        record = images.get_record(job['similarity_id'],self.root)
        self.assertEqual([g['paths'] for g in record['groups']], [['z_first.jpg','a_second.png'],['third.jpg']])
        result = similarity.results(self.root, images.library(self.root)['items'])
        self.assertEqual(result['algorithm'], similarity.image_features.ALGORITHM)
        merged = similarity.merge(self.root, ['a_second.png','third.jpg'], record['id'])
        self.assertEqual(merged['algorithm'], result['algorithm'])
        self.assertEqual(self.before, {p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in self.root.iterdir()})

    @unittest.skipUnless(image_metadata.status()['ready'],'ExifTool integration')
    def test_confirm_group_first_name_metadata_and_exact_undo(self):
        record=self.scan();group=record['groups'][0]
        plan=similarity.plan(self.root,record['id'],group['id'])
        self.assertEqual([p['destination'] for p in plan['items']],['z_first_00001.jpg','z_first_00002.png'])
        self.assertEqual(plan['groups'],1)
        self.assertEqual(plan['items'][1]['sort_time'],'2024-01-02T12:00:01')
        images.execute(self.root,plan,images.new_job(self.root,'organize'))
        result=similarity.results(self.root,images.library(self.root)['items'])
        self.assertEqual(result['groups'][0]['state'],'confirmed')
        with Image.open(self.root/'z_first_00002.png') as picture:
            self.assertEqual(picture.getexif().get_ifd(34665)[36867],'2024:01:02 12:00:01')
        with self.assertRaises(ValueError):similarity.plan(self.root,record['id'],group['id'])
        self.scan()
        repeated=self.scan()
        self.assertEqual(repeated['groups'][0]['state'],'confirmed','Rescanning must not propose renaming a confirmed group again')
        images.undo(self.root,images.get_record(plan['id'],self.root),images.new_job(self.root,'undo'))
        self.assertEqual(self.before,{p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in self.root.iterdir() if p.is_file()})
        restored=similarity.results(self.root,images.library(self.root)['items'])
        self.assertEqual(restored['groups'][0]['state'],'proposed')
        self.assertEqual(restored['id'],repeated['id'],'Updating group state must preserve the latest scan ordering')

    def test_source_changes_and_name_collisions_block_confirmation(self):
        record=self.scan();group=record['groups'][0]
        (self.root/'z_first_00001.jpg').write_bytes(b'existing')
        with self.assertRaises(ValueError):similarity.plan(self.root,record['id'],group['id'])
        (self.root/'z_first.jpg').write_bytes(b'user edit')
        self.assertEqual(similarity.results(self.root,images.library(self.root)['items'])['groups'][0]['state'],'stale')
        with self.assertRaises(ValueError):similarity.plan(self.root,record['id'],group['id'])

    def test_unavailable_model_does_not_create_filename_or_category_groups(self):
        with patch.object(similarity,'status',return_value={'ready':False,'reason':'missing model'}):
            with self.assertRaises(ValueError):similarity.scan(self.root,images.new_job(self.root,'scan'),'',True)
        self.assertIsNone(similarity.results(self.root,images.library(self.root)['items']))


    def test_manual_cross_group_merge_moves_only_selected_members_and_is_read_only(self):
        record=self.scan()
        merged=similarity.merge(self.root,['a_second.png','third.jpg'],record['id'])
        self.assertEqual([g['paths'] for g in merged['groups']],[['z_first.jpg'],['a_second.png','third.jpg']])
        self.assertEqual(merged['groups'][1]['method'],'manual')
        self.assertEqual(self.before,{p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in self.root.iterdir()})
        self.assertEqual(len({p for g in merged['groups'] for p in g['paths']}),3)
        self.assertEqual(merged['groups'][1]['state'],'proposed')
        again=self.scan()
        self.assertIn(['a_second.png','third.jpg'],[g['paths'] for g in again['groups']])
        self.assertEqual(similarity.results(self.root,images.library(self.root)['items'])['id'],again['id'])
        with self.assertRaises(ValueError):similarity.merge(self.root,['a_second.png','third.jpg'],record['id'])
        with self.assertRaises(ValueError):similarity.merge(self.root,['../outside.jpg','third.jpg'])

    def test_close_times_do_not_merge_different_pictures_and_default_is_50(self):
        from app.image_api import ScanRequest
        self.assertEqual(ScanRequest().threshold,.50)
        self.assertNotIn('time_window',ScanRequest.model_fields)
        # These files were all created together; timestamp proximity has no effect.
        vectors={'z_first.jpg':np.array([1.,0.,0.]),'a_second.png':np.array([0.,1.,0.]),'third.jpg':np.array([0.,0.,1.])}
        with patch.object(similarity,'status',return_value={'ready':True,'engine':'dinov2'}),patch.object(similarity,'vector',side_effect=lambda p,*args:vectors[p.name]):
            job=images.new_job(self.root,'scan');similarity.scan(self.root,job,'',True)
        record=images.get_record(job['similarity_id'],self.root)
        self.assertEqual(record['threshold'],.50)
        self.assertEqual([len(g['paths']) for g in record['groups']],[1,1,1])
        self.assertFalse(any(g.get('method')=='time' for g in record['groups']))

    def test_default_scan_processes_every_image_beyond_200(self):
        items=[]
        for i in range(205):
            path=self.root/f'limit_{i:03}.jpg';path.write_bytes(b'test')
            items.append({'path':path.name,'name':path.name,'date':'2024-01-02T12:00:00','fingerprint':images.fingerprint(path),'date_source':'EXIF 拍摄时间'})
        with patch.object(images,'library',return_value={'items':items,'errors':[]}),patch.object(similarity,'status',return_value={'ready':True,'engine':'dinov2'}),patch.object(similarity,'vector',return_value=np.array([1.,0.])) as model:
            job=images.new_job(self.root,'scan');similarity.scan(self.root,job,'',True)
        self.assertEqual(model.call_count,205)
        self.assertEqual((job['completed'],job['total']),(205,205))
        record=images.get_record(job['similarity_id'],self.root)
        self.assertEqual((record['scanned_count'],record['available_count'],record['scan_limit']),(205,205,None))
        self.assertEqual(sum(len(g['paths']) for g in record['groups']),205)
        self.assertEqual(len(record['groups']),1,'Candidate window must not split a continuous 205-photo group')

    def test_inactive_group_expires_and_zero_restores_unlimited_candidates(self):
        items=[]
        for i in range(31):
            path=self.root/f'recent_{i:03}.jpg';path.write_bytes(b'test')
            items.append({'path':path.name,'name':path.name,'date':f'2024-01-01T00:00:{i:02}','fingerprint':images.fingerprint(path)})
        def vector(path,*args):
            return np.array([1.,0.]) if path.name in {'recent_000.jpg','recent_030.jpg'} else np.array([0.,1.])
        for window,expected in [(20,3),(0,2)]:
            with patch.object(images,'library',return_value={'items':items,'errors':[]}),patch.object(similarity,'status',return_value={'ready':True,'engine':'dinov2'}),patch.object(similarity,'vector',side_effect=vector):
                job=images.new_job(self.root,'scan')
                similarity.scan(self.root,job,'',True,parameters={**similarity.similarity_settings.defaults(),'candidate_lookback':window})
            record=images.get_record(job['similarity_id'],self.root)
            self.assertEqual(len(record['groups']),expected)
            self.assertEqual(record['parameters']['candidate_lookback'],window)


    @unittest.skipUnless(image_metadata.status()['ready'],'ExifTool integration')
    def test_merge_confirmed_groups_and_undo_keeps_each_photo_in_one_group(self):
        record=self.scan()
        plans=[]
        for group in record['groups']:
            plan=similarity.plan(self.root,record['id'],group['id'])
            images.execute(self.root,plan,images.new_job(self.root,'organize'));plans.append(plan)
        paths=[plans[0]['items'][0]['destination'],plans[1]['items'][0]['destination']]
        merged=similarity.merge(self.root,paths,record['id'])
        manual=next(g for g in merged['groups'] if g.get('method')=='manual')
        plan=similarity.plan(self.root,merged['id'],manual['id'])
        images.execute(self.root,plan,images.new_job(self.root,'organize'));plans.append(plan)
        for plan in reversed(plans):
            images.undo(self.root,images.get_record(plan['id'],self.root),images.new_job(self.root,'undo'))
        self.assertEqual(self.before,{p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in self.root.iterdir() if p.is_file()})
        result=similarity.results(self.root,images.library(self.root)['items'])
        memberships=[p for g in result['groups'] for p in g['paths']]
        self.assertEqual(len(memberships),3);self.assertEqual(len(set(memberships)),3)
        self.assertFalse(any(g['state']=='stale' for g in result['groups']))


    def test_trash_preflight_rejects_changed_outside_and_backup_files(self):
        from unittest.mock import Mock
        target=self.root/'z_first.jpg';stamp=images.fingerprint(target);trash=Mock()
        for entries in [[{'path':'z_first.jpg','fingerprint':'old'}],[{'path':'z_first.jpg','fingerprint':stamp},{'path':'../outside.jpg','fingerprint':'x'}],[{'path':'_IMAGE_TOOL/backups/first.jpg','fingerprint':'x'}]]:
            with self.assertRaises(ValueError):images.trash_images(self.root,entries,trash)
        trash.assert_not_called();self.assertTrue(target.exists())

    def test_partial_trash_updates_groups_and_retains_failed_file(self):
        self.scan()
        entries=[{'path':p,'fingerprint':images.fingerprint(self.root/p)} for p in ['z_first.jpg','a_second.png']]
        def recycle(path):
            if Path(path).suffix=='.png':raise PermissionError('in use')
            Path(path).unlink()
        outcome=images.trash_images(self.root,entries,recycle)
        self.assertEqual(outcome['deleted_paths'],['z_first.jpg'])
        self.assertEqual(outcome['errors'][0]['path'],'a_second.png')
        self.assertTrue((self.root/'a_second.png').exists())
        result=similarity.results(self.root,images.library(self.root)['items'])
        self.assertEqual(result['groups'][0]['paths'],['a_second.png'])
        self.assertEqual(result['groups'][0]['first'],'a_second.png')
        self.assertFalse(any(g['state']=='stale' for g in result['groups']))
        self.assertFalse(any(p['path']=='z_first.jpg' for p in images.library(self.root)['items']))

    def test_noop_recycle_is_reported_as_failure(self):
        item={'path':'z_first.jpg','fingerprint':images.fingerprint(self.root/'z_first.jpg')}
        result=images.trash_images(self.root,[item],lambda path:None)
        self.assertEqual(result['deleted'],0);self.assertEqual(len(result['errors']),1)
        self.assertTrue((self.root/'z_first.jpg').exists())

    def test_default_recycle_batches_one_hundred_files_per_native_operation(self):
        entries=[];calls=[]
        for i in range(105):
            path=self.root/f'batch_{i:03}.jpg';path.write_bytes(b'test')
            entries.append({'path':path.name,'fingerprint':images.fingerprint(path)})
        def recycle(paths):
            calls.append(list(paths))
            for path in paths:Path(path).unlink()
        with patch('send2trash.send2trash',side_effect=recycle):
            outcome=images.trash_images(self.root,entries)
        self.assertEqual([len(call) for call in calls],[100,5])
        self.assertEqual(outcome['deleted'],105);self.assertEqual(outcome['errors'],[])

    def test_batch_partial_failure_retries_survivors_and_returns_updated_groups_without_library_reload(self):
        self.scan();names=['z_first.jpg','a_second.png','third.jpg']
        entries=[{'path':p,'fingerprint':images.fingerprint(self.root/p)} for p in names]
        calls=[]
        def recycle(paths):
            calls.append(list(paths))
            if len(paths)>1:
                Path(paths[0]).unlink();raise PermissionError('batch stopped')
            if paths[0].endswith('.png'):raise PermissionError('in use')
            Path(paths[0]).unlink()
        with patch.object(images,'library',side_effect=AssertionError('No full directory refresh')):
            outcome=images.trash_images(self.root,entries,batch_fn=recycle)
        self.assertEqual(outcome['deleted_paths'],['z_first.jpg','third.jpg'])
        self.assertEqual([e['path'] for e in outcome['errors']],['a_second.png'])
        self.assertEqual(len(calls),3)
        self.assertEqual(outcome['similarity']['groups'][0]['paths'],['a_second.png'])
        self.assertEqual(outcome['similarity']['groups'][0]['first'],'a_second.png')
        self.assertEqual(outcome['similarity']['groups'][0]['state'],'proposed')

    def test_batch_failure_does_not_recycle_a_replacement_file(self):
        names=['z_first.jpg','a_second.png'];entries=[{'path':p,'fingerprint':images.fingerprint(self.root/p)} for p in names]
        def recycle(paths):
            self.assertEqual(len(paths),2,'Replacement must never be retried')
            Path(paths[0]).unlink();Path(paths[1]).write_bytes(b'new replacement')
            raise PermissionError('batch stopped')
        outcome=images.trash_images(self.root,entries,batch_fn=recycle)
        self.assertEqual(outcome['deleted_paths'],['z_first.jpg'])
        self.assertEqual((self.root/'a_second.png').read_bytes(),b'new replacement')
        self.assertEqual(outcome['errors'][0]['error'],'图片已变化')

    def test_trash_api_uses_batch_and_returns_projection(self):
        import asyncio
        from app import image_api
        self.scan()
        request=image_api.TrashImagesRequest(items=[{'path':'z_first.jpg','fingerprint':images.fingerprint(self.root/'z_first.jpg')}])
        def recycle(paths):
            self.assertIsInstance(paths,list)
            for path in paths:Path(path).unlink()
        with patch.object(image_api,'active',None),patch.object(image_api,'library_lock',asyncio.Lock()),patch('send2trash.send2trash',side_effect=recycle):
            outcome=asyncio.run(image_api.trash_images(request))
        self.assertEqual(outcome['deleted'],1)
        self.assertEqual(outcome['similarity']['groups'][0]['paths'],['a_second.png'])


