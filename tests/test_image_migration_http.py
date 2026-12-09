"""Opt-in disposable HTTP migration. IMAGE_TOOL_MIGRATION_HTTP=1 enables it."""
import json,os,socket,subprocess,sys,tempfile,time,unittest,urllib.request
from pathlib import Path
from unittest.mock import patch
from PIL import Image
from app import image_tool as images,config

@unittest.skipUnless(os.environ.get('IMAGE_TOOL_MIGRATION_HTTP')=='1','opt-in disposable HTTP migration')
class MigrationHTTPTests(unittest.TestCase):
    def test_move_and_restart_keep_confirmed_groups(self):
        with tempfile.TemporaryDirectory(dir='.testdata') as directory:
            base=Path(directory).resolve();source=base/'photos';source.mkdir();nas=base/'nas';nas.mkdir();data=base/'data';data.mkdir()
            Image.new('RGB',(30,40),'teal').save(source/'a.jpg');(source/'a.mov').write_bytes(b'companion')
            (source/'_IMAGE_TOOL/backups').mkdir(parents=True);(source/'_IMAGE_TOOL/backups/original.bin').write_bytes(b'local backup')
            database=data/'.workbuddy/image_tool/library.sqlite3'
            with patch.object(images,'DB_FILE',database),patch.object(config,'SETTINGS_FILE',data/'settings.json'):
                config.save_settings({'image_root':str(source)})
                item=images.library(source)['items'][0]
                images.save_record({'id':'confirmed','root':str(source),'kind':'similarity','state':'done','engine':'manual','threshold':.5,'groups':[{'id':'g','name':'a','paths':['a.jpg'],'first':'a.jpg','date':item['date'],'state':'confirmed','method':'manual','fingerprints':{'a.jpg':item['fingerprint']}}]})
            original=images.file_hash(source/'a.jpg');mtime=(source/'a.jpg').stat().st_mtime_ns
            with socket.socket() as listener:listener.bind(('127.0.0.1',0));port=listener.getsockname()[1]
            address=f'http://127.0.0.1:{port}'
            def request(path,body=None):
                req=urllib.request.Request(address+path,data=json.dumps(body).encode() if body is not None else None,headers={'Content-Type':'application/json'})
                with urllib.request.urlopen(req,timeout=30) as response:return json.load(response)
            def start():
                process=subprocess.Popen([sys.executable,'-X','utf8','-m','uvicorn','app.main:app','--host','127.0.0.1','--port',str(port),'--log-level','error'],env={**os.environ,'VIDEO_NAS_DATA_DIR':str(data)},stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0)
                for _ in range(100):
                    if process.poll() is not None:raise RuntimeError('isolated server exited')
                    try:request('/api/images/settings');return process
                    except OSError:time.sleep(.1)
                process.terminate();process.wait(10);raise RuntimeError('startup timeout')
            process=start()
            try:
                plan=request('/api/images/migration/plan',{'target':str(nas)})
                self.assertTrue(source.exists());self.assertFalse((nas/'photos').exists())
                job=request('/api/images/migration/'+plan['id']+'/execute',{})
                for _ in range(200):
                    job=request('/api/images/jobs/'+job['id'])
                    if job['state']!='running':break
                    time.sleep(.1)
                self.assertEqual(job['state'],'done',job)
                self.assertEqual(request('/api/images/settings')['root'],str(nas/'photos'))
                self.assertEqual(request('/api/images/library')['similarity']['groups'][0]['state'],'confirmed')
                self.assertEqual((source/'_IMAGE_TOOL/backups/original.bin').read_bytes(),b'local backup')
                self.assertFalse((nas/'photos/_IMAGE_TOOL').exists());self.assertFalse((source/'a.jpg').exists())
                self.assertEqual(images.file_hash(nas/'photos/a.jpg'),original)
                import sqlite3
                from contextlib import closing
                with closing(sqlite3.connect(database)) as db:
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM records WHERE root=?',(str(source),)).fetchone()[0],0)
                self.assertEqual((nas/'photos/a.jpg').stat().st_mtime_ns,mtime)
                self.assertEqual((nas/'photos/a.mov').read_bytes(),b'companion')
            finally:process.terminate();process.wait(10)
            process=start()
            try:
                self.assertEqual(request('/api/images/library')['similarity']['groups'][0]['state'],'confirmed')
                self.assertEqual(request('/api/images/jobs')['jobs'][0]['kind'],'migration')
            finally:process.terminate();process.wait(10)
