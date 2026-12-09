import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
import numpy as np
from app import image_matching as rules, image_ocr, image_tool as images, image_similarity as similarity, image_similarity_settings as settings, config


class OrderedRulesTests(unittest.TestCase):
    def setUp(self):
        self.value=np.eye(60,dtype=np.float32)[:17]
        self.head=np.eye(60,dtype=np.float32)[17:34]
        self.p={**settings.defaults(),'grid_size':4,'center_priority':True,'center_min_matches':3,
                'edge_priority':True,'edge_threshold':.9,'shift_priority':True,'shift_threshold':.9,'text_priority':True}
        self.fallback=Mock(return_value=(None,0.))

    def choose(self,heads=None,**kwargs):
        heads=np.array([self.head]) if heads is None else heads
        return rules.choose(self.value,heads,heads,.5,self.p,self.fallback,**kwargs)

    def test_three_central_hits_suffice_without_average_gate_and_four_is_configurable(self):
        for i in [2,3,6]:self.head[i]=.6*self.value[i]+.8*self.head[i]
        self.assertEqual(self.choose()[2]['rule'],'central')
        self.assertEqual(self.choose()[2]['matched_blocks'],3)
        self.p['center_min_matches']=4
        self.assertIsNone(self.choose()[0])
        self.fallback.assert_called_once()

    def test_inactive_old_shortcut_cannot_steal_a_recent_group(self):
        old=self.value.copy();recent=self.head.copy()
        fallback=Mock(return_value=(0,.8));parameters={**self.p,'candidate_lookback':20}
        result=rules.choose_recent(self.value,np.array([old,recent]),np.array([old,recent]),.5,parameters,fallback,
                                   position=50,last_seen=[0,49])
        self.assertEqual(result[0],1);self.assertEqual(result[2]['rule'],'full_frame')
        self.assertEqual(result[2]['candidate_age'],1)
        self.assertEqual(fallback.call_args.args[1].shape[0],1)
        control=rules.choose_recent(self.value,np.array([old,recent]),np.array([old,recent]),.5,{**parameters,'candidate_lookback':0},fallback,
                                    position=50,last_seen=[0,49])
        self.assertEqual(control[0],0);self.assertEqual(control[2]['rule'],'central')

    def test_recent_window_uses_last_member_and_preserves_offset_mapping(self):
        parameters={**self.p,'candidate_lookback':20}
        result=rules.choose_recent(self.value,np.array([self.value]),np.array([self.value]),.5,parameters,self.fallback,
                                   position=1000,last_seen=[999])
        self.assertEqual(result[0],0,'An uninterrupted long group stays active')
        result=rules.choose_recent(self.value,np.array([self.value]),np.array([self.value]),.5,parameters,self.fallback,
                                   position=1000,last_seen=[0])
        self.assertIsNone(result[0]);self.assertEqual(result[2]['rejected_by'],'candidate_window')
        self.fallback.assert_not_called()
        heads=np.array([self.head,self.head])
        result=rules.choose_recent(self.value,heads,heads,.5,parameters,self.fallback,position=50,last_seen=[0,49],
                                   previous={'vector':self.value,'group_index':1,'path':'previous.jpg'})
        self.assertEqual(result[0],1);self.assertEqual(result[2]['rule'],'offset')

    def test_recent_then_color_filter_remaps_scale_evidence_to_original_group(self):
        from app.image_scale import BOXES
        candidate=self.head.copy();candidate[0]=.65*self.value[0]+np.sqrt(1-.65**2)*candidate[0]
        heads=np.array([self.value,self.value,candidate]);windows=np.tile(self.value[0],(len(BOXES),1))
        loader=Mock(return_value=windows)
        parameters={**self.p,'candidate_lookback':20,'color_guard':True,'scale_priority':True}
        result=rules.choose_recent(self.value,heads,heads,.5,parameters,self.fallback,position=50,last_seen=[0,49,49],
                                   color_scores=np.array([.9,.1,.9]),scale_loader=lambda:windows,head_scale_loader=loader)
        self.assertEqual(result[0],2);self.assertEqual(result[2]['rule'],'scale')
        loader.assert_called_once_with(2)

    def test_bidirectional_scale_requires_visual_floor_gain_and_preserves_color_guard(self):
        from app.image_scale import BOXES
        self.p.update(scale_priority=True,scale_threshold=.90,scale_global_min=.60,scale_min_gain=.05,color_guard=True)
        self.head[0]=.65*self.value[0]+np.sqrt(1-.65**2)*self.head[0]
        neutral=np.tile(np.eye(60)[55],(len(BOXES),1))
        reference=neutral.copy();reference[4]=self.value[0]
        current=neutral.copy()
        loader=Mock(return_value=reference)
        result=self.choose(scale_loader=lambda:current,head_scale_loader=loader,color_scores=np.array([.8]))
        self.assertEqual(result[2]['rule'],'scale')
        self.assertEqual(result[2]['direction'],'current_full_to_reference_region')
        self.assertEqual(result[2]['region'],5)
        self.assertEqual(result[2]['box'],list(BOXES[4]))
        current[3]=self.head[0]
        result=self.choose(scale_loader=lambda:current,head_scale_loader=lambda i:neutral,color_scores=np.array([.8]))
        self.assertEqual(result[2]['direction'],'current_region_to_reference_full')
        self.p['scale_min_gain']=.40
        self.assertIsNone(self.choose(scale_loader=lambda:current,head_scale_loader=loader,color_scores=np.array([.8]))[0])
        self.p['scale_min_gain']=.05
        loader.reset_mock()
        self.assertIsNone(self.choose(scale_loader=lambda:current,head_scale_loader=loader,color_scores=np.array([.59]))[0])
        loader.assert_not_called()

    def test_scale_loaders_are_lazy_and_candidate_mapping_is_preserved(self):
        from app.image_scale import BOXES
        self.p.update(scale_priority=True,color_guard=True)
        self.head[0]=.65*self.value[0]+np.sqrt(1-.65**2)*self.head[0]
        windows=np.tile(self.value[0],(len(BOXES),1));loader=Mock(return_value=windows)
        result=self.choose(heads=np.stack([self.head,self.head]),color_scores=np.array([.2,.8]),scale_loader=lambda:windows,head_scale_loader=loader)
        self.assertEqual(result[0],1);loader.assert_called_once_with(1)
        for i in [2,3,6]:self.head[i]=self.value[i]
        loader=Mock(side_effect=AssertionError('Central hits must not trigger extra inference'))
        self.assertEqual(self.choose(color_scores=np.array([.8]),scale_loader=loader,head_scale_loader=loader)[2]['rule'],'central')
        loader.assert_not_called()

    def test_central_floor_and_independent_cutoff_must_both_pass(self):
        for i in [2,3,6]:self.head[i]=.59*self.value[i]+np.sqrt(1-.59**2)*self.head[i]
        self.assertIsNone(self.choose()[0],'Three weak blocks must not bypass the 0.60 floor')
        self.p['center_block_threshold']=.58
        self.assertEqual(self.choose()[2]['matched_blocks'],3)
        self.p['block_thresholds']=[.25]*16
        self.p['block_thresholds'][2]=.70
        self.assertIsNone(self.choose()[0],'The per-position cutoff may be stricter than the floor')

    def test_color_guard_cannot_be_bypassed_by_central_offset_or_full_frame(self):
        for i in [2,3,6]:self.head[i]=self.value[i]
        self.p['color_guard']=True
        self.assertIsNone(self.choose(color_scores=np.array([.59]))[0])
        self.fallback.assert_not_called()
        self.assertEqual(self.choose(color_scores=np.array([.60]))[2]['rule'],'central')
        other=self.head.copy();other[2]=np.eye(60)[50];other[3]=np.eye(60)[51];other[6]=np.eye(60)[52]
        self.assertIsNone(self.choose(heads=np.stack([self.head,other]),color_scores=np.array([.2,.8]),
            previous={'vector':self.value,'group_index':0,'path':'prior.jpg'})[0])

    def test_color_guard_remaps_candidate_indices_and_text_loader(self):
        self.head[0]=.8*self.value[0]+.6*self.head[0]
        self.p['color_guard']=True
        loader=Mock(return_value={'samewatermark'})
        group,_,evidence=self.choose(heads=np.stack([self.head,self.head]),color_scores=np.array([.2,.9]),
            text_loader=lambda:{'samewatermark'},head_text_loader=loader)
        self.assertEqual(group,1);self.assertEqual(evidence['color_similarity'],.9);loader.assert_called_once_with(1)

    def test_perimeter_cross_position_boundary_and_no_ocr_when_visual_matches(self):
        self.head[5]=.9*self.value[9]+np.sqrt(.19)*self.head[5]
        loader=Mock(side_effect=AssertionError('OCR should be lazy'))
        group,score,evidence=self.choose(text_loader=loader)
        self.assertEqual(group,0);self.assertEqual(evidence['rule'],'perimeter')
        self.assertEqual(evidence['blocks'],[9,5]);loader.assert_not_called();self.fallback.assert_not_called()

    def test_central_stage_has_priority_over_other_groups_perimeter(self):
        second=self.head.copy();second[5]=self.value[9]
        for i in [2,3,6]:self.head[i]=.6*self.value[i]+.8*self.head[i]
        group,_,evidence=self.choose(heads=np.stack([self.head,second]))
        self.assertEqual(group,0);self.assertEqual(evidence['rule'],'central')

    def test_offset_uses_previous_photo_not_a_group_head(self):
        previous=self.head.copy();previous[6]=.9*self.value[11]+np.sqrt(.19)*previous[6]
        group,_,evidence=self.choose(heads=np.stack([self.head,self.head]),previous={'vector':previous,'group_index':1,'path':'previous.jpg'})
        self.assertEqual(group,1);self.assertEqual(evidence['rule'],'offset')
        self.assertEqual(evidence['previous'],'previous.jpg');self.assertEqual(evidence['blocks'],[11,6])

    def test_text_requires_equal_nonempty_text_and_global_point_four(self):
        self.head[0]=.4*self.value[0]+np.sqrt(.84)*self.head[0]
        loader=Mock(return_value={'scenealpha'})
        head_loader=Mock(return_value={'scenealpha'})
        self.assertEqual(self.choose(text_loader=loader,head_text_loader=head_loader)[2]['rule'],'text')
        self.assertIsNone(self.choose(text_loader=lambda:set(),head_text_loader=head_loader)[0])
        self.head[0]=.39*self.value[0]+np.sqrt(1-.39**2)*np.eye(60)[17]
        loader.reset_mock();self.choose(text_loader=loader,head_text_loader=head_loader);loader.assert_not_called()

    def test_ocr_cache_empty_results_confidence_and_fingerprint(self):
        from PIL import Image
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as directory:
            base=Path(directory);path=base/'sample.jpg';Image.new('RGB',(100,100),'white').save(path)
            recognizer=Mock(return_value=SimpleNamespace(txts=('A B-12','X','不可信'),scores=(.99,.99,.2)))
            with patch.object(images,'DB_FILE',base/'db.sqlite3'),patch.object(image_ocr,'model_info',return_value=({},'mock-model')),patch.object(image_ocr,'engine',return_value=recognizer):
                p={**self.p,'ocr_min_confidence':.75,'ocr_min_chars':2}
                self.assertEqual(image_ocr.texts(path,images.fingerprint(path),p),{'ab12'})
                image_ocr.texts(path,images.fingerprint(path),p);self.assertEqual(recognizer.call_count,1)
                image_ocr.texts(path,images.fingerprint(path),{**p,'ocr_bottom_fraction':.4});self.assertEqual(recognizer.call_count,2)
                Image.new('RGB',(105,100),'black').save(path)
                image_ocr.texts(path,images.fingerprint(path),p);self.assertEqual(recognizer.call_count,3)
        self.assertEqual(image_ocr.normalize(' Ａ- B：12 中文 '),'ab12中文')


@unittest.skipUnless(os.environ.get('IMAGE_TOOL_OCR_SMOKE')=='1','opt-in real local OCR scan')
class OCRSmokeTests(unittest.TestCase):
    def test_real_bottom_text_scan_and_original_hashes(self):
        from PIL import Image, ImageDraw, ImageFont
        from contextlib import ExitStack
        with tempfile.TemporaryDirectory(dir='.testdata') as directory,ExitStack() as stack:
            base=Path(directory).resolve();root=base/'photos';root.mkdir()
            for module,key,value in [(images,'DB_FILE',base/'library.sqlite3'),(images,'BASE',base/'data'),(config,'SETTINGS_FILE',base/'settings.json')]:stack.enter_context(patch.object(module,key,value))
            config.save_settings({'image_root':str(root)})
            font=ImageFont.truetype('C:/Windows/Fonts/arial.ttf',48) if os.name=='nt' else ImageFont.load_default(size=48)
            for name,color in [('a.jpg','teal'),('b.jpg','orange')]:
                im=Image.new('RGB',(1200,800),'white');draw=ImageDraw.Draw(im);draw.rectangle((0,0,1200,540),fill=color);draw.text((650,680),'SCENE ALPHA 2026',font=font,fill='black');im.save(root/name)
            hashes=[images.file_hash(path) for path in sorted(root.iterdir())]
            a=np.eye(60,dtype=np.float32)[:17];b=np.eye(60,dtype=np.float32)[17:34];b[0]=.45*a[0]+np.sqrt(1-.45**2)*b[0]
            p={**settings.defaults(),'grid_size':4,'center_priority':True,'edge_priority':True,'edge_threshold':.9,'shift_priority':True,'text_priority':True}
            with patch.object(similarity,'status',return_value={'ready':True,'engine':'dinov2'}),patch.object(similarity,'vector',side_effect=[a,b]):
                job=images.new_job(root,'scan');similarity.scan(root,job,'',True,parameters=p)
            record=images.get_record(job['similarity_id'],root)
            self.assertEqual(len(record['groups']),1)
            self.assertEqual(record['groups'][0]['matches']['b.jpg']['rule'],'text')
            self.assertEqual(hashes,[images.file_hash(path) for path in sorted(root.iterdir())])
