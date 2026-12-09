"""Opt-in real ONNX/HTTP parameter snapshot and restart persistence check.
IMAGE_TOOL_GRID_HTTP=1 python -m unittest discover -s tests -p test_image_grid_http.py -v
"""
import hashlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from PIL import Image
from app import dinov2, image_similarity_settings as settings


@unittest.skipUnless(os.environ.get('IMAGE_TOOL_GRID_HTTP')=='1','opt-in real DINOv2 HTTP test')
class GridHTTPTests(unittest.TestCase):
    def test_parameters_scan_cache_and_restart(self):
        with tempfile.TemporaryDirectory(dir='.testdata') as directory:
            base=Path(directory).resolve();root=base/'photos';root.mkdir();data=base/'data';data.mkdir()
            for name in ['a.jpg','b.jpg','c.jpg']:Image.new('RGB',(181,137),'teal').save(root/name)
            before={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in root.iterdir()}
            (data/'settings.json').write_text(json.dumps({'image_root':str(root)}),encoding='utf-8')
            with socket.socket() as listener:listener.bind(('127.0.0.1',0));port=listener.getsockname()[1]
            address=f'http://127.0.0.1:{port}'
            env={**os.environ,'VIDEO_NAS_DATA_DIR':str(data),'VIDEO_NAS_DINOV2_DIR':str(dinov2.MODEL_DIR.resolve())}
            def request(path,body=None,method=None):
                req=urllib.request.Request(address+path,data=json.dumps(body).encode() if body is not None else None,method=method,headers={'Content-Type':'application/json'})
                with urllib.request.urlopen(req,timeout=20) as response:return json.load(response)
            def start():
                process=subprocess.Popen([sys.executable,'-X','utf8','-m','uvicorn','app.main:app','--host','127.0.0.1','--port',str(port),'--log-level','error'],env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0)
                for _ in range(100):
                    if process.poll() is not None:raise RuntimeError('isolated service exited')
                    try:request('/api/images/settings');return process
                    except OSError:time.sleep(.05)
                process.terminate();process.wait(10);raise RuntimeError('startup timeout')
            def finish(job):
                for _ in range(300):
                    value=request('/api/images/jobs/'+job['id'])
                    if value['state']!='running':return value
                    time.sleep(.1)
                raise RuntimeError('job timeout')
            process=start()
            try:
                self.assertTrue(request('/api/images/engine')['ready'])
                saved={**settings.defaults(),'grid_size':4,'threshold':.75,'scan_limit':0,'inference_batch':8,
                       'center_priority':True,'center_min_matches':3,'edge_priority':True,'edge_threshold':.90,
                       'shift_priority':True,'shift_threshold':.90,'text_priority':True,'text_global_threshold':.40,
                       'color_guard':True,'color_similarity_min':.60,
                       'scale_priority':True,'scale_threshold':.80,'scale_global_min':.50,'scale_min_gain':.10}
                request('/api/images/similarity-settings',saved,'PUT')
                with self.assertRaises(urllib.error.HTTPError) as invalid:
                    request('/api/images/similarity-settings',{**saved,'global_weight':.9},'PUT')
                self.assertEqual(invalid.exception.code,422)
                with self.assertRaises(urllib.error.HTTPError) as invalid_grid:
                    request('/api/images/similarity-settings',{**saved,'block_thresholds':[.5]*9},'PUT')
                self.assertEqual(invalid_grid.exception.code,422)
                saved['block_thresholds']=[None]*7+[.45]+[None]*8
                request('/api/images/similarity-settings',saved,'PUT')
                explicit={**saved,'grid_size':2,'scan_limit':2,'inference_batch':3}
                explicit['block_thresholds']=[]
                job=finish(request('/api/images/scan',{'parameters':explicit}))
                self.assertEqual(job['state'],'done',job)
                self.assertEqual(job['parameters'],explicit)
                self.assertEqual(job['total'],2)
                # Also exercise 4x4 and batch=8 against the actual dynamic ONNX model.
                job=finish(request('/api/images/scan',{}))
                self.assertEqual(job['state'],'done',job)
                self.assertEqual(job['parameters'],saved)
                self.assertEqual(job['total'],3)
                result=request('/api/images/library')['similarity']
                self.assertEqual(result['parameters'],saved)
                self.assertEqual(sum(len(g['paths']) for g in result['groups']),3)
                request('/api/images/groups/merge',{'scan_id':result['id'],'paths':['a.jpg','b.jpg']})
                job=finish(request('/api/images/scan',{'parameters':{**saved,'scan_limit':2}}))
                self.assertEqual(job['state'],'done',job)
                self.assertEqual((job['total'],job['skipped_count']),(1,2))
                self.assertEqual(job['current'],'c.jpg')
                manual=request('/api/images/library')['similarity']
                self.assertTrue(any(g.get('method')=='manual' and set(g['paths'])=={'a.jpg','b.jpg'} for g in manual['groups']))
                # Restore saved defaults as the request snapshot for the persistence assertion.
                finish(request('/api/images/scan',{}))
                process.terminate();process.wait(10);process=start()
                self.assertEqual(request('/api/images/similarity-settings')['parameters'],saved)
                self.assertEqual(request('/api/images/library')['similarity']['parameters'],saved)
                self.assertEqual(before,{p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in root.iterdir()})
                original_result=request('/api/images/library')['similarity']['id']
                entries=request('/api/images/history')['directories']
                self.assertEqual(len(entries),1)
                original_history=entries[0]['id']
                other=base/'other-photos';other.mkdir();Image.new('RGB',(80,60),'purple').save(other/'other.png')
                other_before=hashlib.sha256((other/'other.png').read_bytes()).hexdigest()
                request('/api/images/settings',{'root':str(other)})
                self.assertEqual(finish(request('/api/images/scan',{}))['state'],'done')
                entries=request('/api/images/history')['directories']
                self.assertEqual(len(entries),2)
                other_history=next(entry['id'] for entry in entries if entry['root']==str(other))
                request('/api/images/settings',{'root':str(root)})
                self.assertEqual(request('/api/images/library')['similarity']['id'],original_result)
                result=request('/api/images/history/'+other_history,method='DELETE')
                self.assertFalse(result['cleared_current'])
                self.assertEqual(other_before,hashlib.sha256((other/'other.png').read_bytes()).hexdigest())
                result=request('/api/images/history/'+original_history,method='DELETE')
                self.assertTrue(result['cleared_current'])
                self.assertFalse(request('/api/images/settings')['configured'])
                self.assertEqual(request('/api/images/history')['directories'],[])
                self.assertEqual(before,{p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in root.iterdir()})
            finally:
                process.terminate();process.wait(10)


if __name__=='__main__':unittest.main()
