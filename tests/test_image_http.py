"""Opt-in actual HTTP/process-restart/ExifTool roundtrip on disposable images.
IMAGE_TOOL_HTTP_SMOKE=1 python -m unittest discover -s tests -p test_image_http.py -v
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
import urllib.request
from pathlib import Path

from PIL import Image
from app import image_metadata


@unittest.skipUnless(os.environ.get('IMAGE_TOOL_HTTP_SMOKE')=='1' and image_metadata.status()['ready'],'opt-in local HTTP + ExifTool smoke test')
class ImageHTTPTests(unittest.TestCase):
    def test_original_rename_metadata_restart_and_exact_undo(self):
        with tempfile.TemporaryDirectory(dir='.testdata') as tmp:
            base=Path(tmp).resolve();root=base/'photos';data=base/'data';root.mkdir();data.mkdir()
            for name,format in [('image2.jpg','JPEG'),('image10.png','PNG')]:Image.new('RGB',(90,60),'teal').save(root/name,format=format)
            before={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in root.iterdir()}
            (data/'settings.json').write_text(json.dumps({'image_root':str(root)}),encoding='utf-8')
            with socket.socket() as listener:listener.bind(('127.0.0.1',0));port=listener.getsockname()[1]
            env={**os.environ,'VIDEO_NAS_DATA_DIR':str(data),'VIDEO_NAS_EXIFTOOL':image_metadata.command()[-1]}
            if len(image_metadata.command())>1:env['VIDEO_NAS_PERL']=image_metadata.command()[0]
            address=f'http://127.0.0.1:{port}'
            def request(path,body=None):
                req=urllib.request.Request(address+path,data=json.dumps(body).encode() if body is not None else None,headers={'Content-Type':'application/json'})
                with urllib.request.urlopen(req,timeout=15) as response:return json.load(response)
            def start():
                process=subprocess.Popen([sys.executable,'-m','uvicorn','app.main:app','--host','127.0.0.1','--port',str(port),'--log-level','error'],env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0)
                for _ in range(100):
                    if process.poll() is not None:raise RuntimeError('test service exited')
                    try:request('/api/images/settings');return process
                    except OSError:time.sleep(.05)
                process.terminate();process.wait(10);raise RuntimeError('test service startup timeout')
            def finish(job):
                for _ in range(150):
                    job=request('/api/images/jobs/'+job['id'])
                    if job['state']!='running':return job
                    time.sleep(.1)
                raise RuntimeError('test job timeout')
            process=start()
            try:
                self.assertEqual(len(request('/api/images/library')['items']),2)
                request('/api/images/assign',{'paths':list(before),'group':'nature'})
                plan=request('/api/images/plans',{'paths':['image10.png','image2.jpg'],'sort':'manual','write_exif':True,'write_mtime':True,'start_time':'2024-01-02T03:04:05','interval':30})
                self.assertEqual(plan['items'][0]['source'],'image10.png')
                self.assertEqual(before,{p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in root.iterdir()})
                completed=finish(request('/api/images/plans/'+plan['id']+'/execute',{}))
                self.assertEqual(completed['state'],'done')
                delta=request('/api/images/jobs/'+completed['id']+'/changes',{'paths':list(before)})
                self.assertEqual(set(delta['removed']),set(before))
                self.assertEqual({p['path'] for p in delta['items']},{p['destination'] for p in plan['items']})
                summary=request('/api/images/plans')['plans'][0]
                self.assertEqual(summary['count'],2);self.assertEqual(summary['applied_count'],2);self.assertNotIn('items',summary)
                process.terminate();process.wait(10);process=start()
                restored=request('/api/images/plans/'+plan['id'])
                self.assertEqual(len(restored['applied']),2)
                for item in restored['applied']:
                    with Image.open(root/item['destination']) as picture:
                        self.assertEqual(picture.getexif().get_ifd(34665)[36867],item['sort_time'].replace('-',':',2).replace('T',' '))
                self.assertEqual(finish(request('/api/images/plans/'+plan['id']+'/undo',{}))['state'],'done')
                self.assertEqual(before,{p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in root.iterdir() if p.is_file()})
                self.assertEqual(request('/api/images/plans')['plans'][0]['state'],'undone')
                for name in ['image20.jpg','image30.png']:Image.new('RGB',(90,60),'coral').save(root/name)
                batch_before={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in root.iterdir() if p.is_file()}
                first=request('/api/images/groups/merge',{'paths':['image2.jpg','image10.png']})
                second=request('/api/images/groups/merge',{'scan_id':first['id'],'paths':['image20.jpg','image30.png']})
                keep_plan=request('/api/images/groups/'+second['id']+'/'+second['groups'][0]['id']+'/plan',{})
                self.assertEqual(keep_plan['naming_policy'],'keep_numbered')
                self.assertTrue(all(item['source']==item['destination'] for item in keep_plan['items']))
                batch=finish(request('/api/images/groups/confirm',{'scan_id':second['id'],'group_ids':[g['id'] for g in second['groups']]}))
                self.assertEqual(batch['state'],'done',batch)
                self.assertTrue(all((root/name).is_file() for name in batch_before),'Ordered names must survive confirmation')
                result=request('/api/images/library')['similarity']
                self.assertEqual(len(result['groups']),2)
                self.assertTrue(all(g['state']=='confirmed' for g in result['groups']))
                process.terminate();process.wait(10);process=start()
                self.assertTrue(all(g['state']=='confirmed' for g in request('/api/images/library')['similarity']['groups']))
                self.assertEqual(finish(request('/api/images/plans/'+batch['plan_id']+'/undo',{}))['state'],'done')
                self.assertEqual(batch_before,{p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in root.iterdir() if p.is_file()})
                self.assertTrue(all(g['state']=='proposed' for g in request('/api/images/library')['similarity']['groups']))
            finally:
                process.terminate();process.wait(10)
