import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT=Path(__file__).resolve().parents[1]
def module(name, path):
    spec=importlib.util.spec_from_file_location(name,ROOT/path)
    obj=importlib.util.module_from_spec(spec); spec.loader.exec_module(obj); return obj
router=module('router','scripts/model_router_guard.py')
sync=module('sync','scripts/skill_sync.py')
handoff=module('handoff','scripts/handoff_now.py')
wake=module('wake','scripts/wake_sync_check.py')
review=module('review','scripts/mv_daily_review.py')
console=module('console','scripts/render_console.py')
fts=module('fts','archive/fts5_indexer.py')

class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(self.temp.cleanup)
        self.base=Path(self.temp.name)
    def test_router_fail_closed(self):
        roles={'private':{'primary_model':'local','fallback_models':['cloud'],'local_only':True}}
        models={'local':{'locality':'local','endpoint':'http://127.0.0.1:8000','max_privacy':'P2'},'cloud':{'locality':'cloud','endpoint':'https://example.com','max_privacy':'P2'}}
        self.assertEqual(router.resolve_route('private','P2',roles,models,lambda _:False)['decision'],'QUEUE_LOCAL_WAIT')
        self.assertEqual(router.resolve_route('private','P3',roles,models,lambda _:True)['decision'],'BLOCK_P3_NEVER_SEND_TO_LLM')
        self.assertEqual(router.resolve_route('private','P1',roles,models,lambda _:True,allowed_hosts=[])['decision'],'QUEUE_LOCAL_WAIT')
        self.assertEqual(router.resolve_route('private','P2',roles,models,lambda _:True)['selected'],'local')
        models['local']['endpoint']='http://user@example.com'
        self.assertEqual(router.resolve_route('private','P2',roles,models,lambda _:True)['decision'],'QUEUE_LOCAL_WAIT')
    def test_skill_sync_and_rollback(self):
        target=self.base/'skills'
        self.assertEqual(sync.cmd_sync(ROOT,str(target),False,False,['retro-writer']),0)
        f=target/'retro-writer'/'SKILL.md'; original=f.read_text(encoding='utf-8'); f.write_text('local edit',encoding='utf-8')
        self.assertEqual(sync.cmd_sync(ROOT,str(target),False,False,['retro-writer']),4)
        self.assertEqual(sync.cmd_sync(ROOT,str(target),False,True,['retro-writer']),0)
        self.assertEqual(f.read_text(encoding='utf-8'),original)
        self.assertEqual(sync.cmd_rollback(str(target)),0)
        self.assertEqual(f.read_text(encoding='utf-8'),'local edit')
    def test_handoff_and_readonly_wake(self):
        repo=self.base/'repo'; repo.mkdir()
        def git(*args):
            return subprocess.check_output(['git',*args],cwd=repo,text=True,encoding='utf-8').strip()
        git('init'); git('config','user.name','Workspace Maintainer'); git('config','user.email','maintainer@example.com')
        (repo/'file.txt').write_text('one',encoding='utf-8'); git('add','file.txt'); git('commit','-m','initial')
        branch=git('symbolic-ref','--short','HEAD')
        (repo/'file.txt').write_text('two',encoding='utf-8'); before=git('diff','--cached')
        ref,first=handoff.push_wip_snapshot(repo,'desktop-win',branch,'first',push=False)
        self.assertEqual(before,git('diff','--cached'))
        self.assertEqual(git('show',ref+':file.txt'),'two')
        (repo/'file.txt').write_text('three',encoding='utf-8')
        _,second=handoff.push_wip_snapshot(repo,'desktop-win',branch,'second',push=False)
        subprocess.run(['git','merge-base','--is-ancestor',first,second],cwd=repo,check=True)
        self.assertEqual(wake.inspect_repo(repo)['status'],'LOCAL_UNCOMMITTED_CHANGES')
    def test_review_diff_and_atomic(self):
        vault=self.base/'vault'; inbox=vault/'inbox'/'agent'; inbox.mkdir(parents=True)
        f=inbox/'day.md'; f.write_text('private text',encoding='utf-8')
        rel='inbox/agent/day.md'; baseline={rel:hashlib.sha256(f.read_bytes()).hexdigest()}
        self.assertNotIn(rel,review.generate(vault,baseline))
        f.write_text('changed private text',encoding='utf-8')
        result=review.generate(vault,baseline); self.assertIn(rel,result); self.assertNotIn('private text',result)
        out=self.base/'out'/'review.md'; review.atomic_write(out,result); self.assertEqual(out.read_text(encoding='utf-8'),result)
    def test_console(self):
        self.assertIn('Project_01_demo',console.render(json.loads((ROOT/'standards/projects_registry.example.yaml').read_text(encoding='utf-8'))))
    def test_fts_chinese_and_special_query(self):
        src=self.base/'input.ndjson'
        src.write_text(json.dumps({'msg_uid':'a','conv_id':'c','channel':'demo','device':'local','role':'user','text':'跨平台工作区中文检索'},ensure_ascii=False)+'\n',encoding='utf-8')
        db=fts.init_db(self.base/'index.db'); self.addCleanup(db.close)
        self.assertEqual(fts.ingest_jsonl(db,src)['inserted'],1)
        self.assertEqual(fts.search_chats(db,'中文检索')['count'],1)
        self.assertEqual(fts.search_chats(db,'中文检索" OR *')['count'],0)
        self.assertEqual(db.execute('select count(*) from messages').fetchone()[0],1)
    def test_handoff_preserves_file_on_empty_repo_and_default_no_push(self):
        empty_repo=self.base/'empty_repo'; empty_repo.mkdir()
        subprocess.run(['git','init'],cwd=empty_repo,check=True,capture_output=True)
        existing=empty_repo/'HANDOFF.md'; existing.write_text('keep me safe',encoding='utf-8')
        proc=subprocess.run([sys.executable,'-B',str(ROOT/'scripts/handoff_now.py'),'--repo',str(empty_repo)],capture_output=True,text=True)
        self.assertNotEqual(proc.returncode,0)
        self.assertEqual(existing.read_text(encoding='utf-8'),'keep me safe')
        repo=self.base/'repo_default'; repo.mkdir()
        subprocess.run(['git','init'],cwd=repo,check=True,capture_output=True)
        subprocess.run(['git','config','user.name','Workspace Maintainer'],cwd=repo,check=True)
        subprocess.run(['git','config','user.email','maintainer@example.com'],cwd=repo,check=True)
        (repo/'a.txt').write_text('hello',encoding='utf-8')
        (repo/'.env.example').write_text('EXAMPLE_KEY=1',encoding='utf-8')
        subprocess.run(['git','add','a.txt','.env.example'],cwd=repo,check=True)
        subprocess.run(['git','commit','-m','init'],cwd=repo,check=True,capture_output=True)
        (repo/'.env.example').write_text('EXAMPLE_KEY=2',encoding='utf-8')
        (repo/'HANDOFF.md').write_text('old handoff',encoding='utf-8')
        env=dict(os.environ,DESK_WEBHOOK_URL='http://127.0.0.1:9/never-called')
        res=subprocess.check_output([sys.executable,'-B',str(ROOT/'scripts/handoff_now.py'),'--repo',str(repo),'--host','desktop-win','--note','n1'],text=True,env=env)
        payload=json.loads(res)
        self.assertFalse(payload['pushed'])
        self.assertFalse(payload['notified'])
        self.assertIn('old handoff',(repo/'HANDOFF.md').read_text(encoding='utf-8'))
        shown=subprocess.check_output(['git','show',payload['ref']+':.env.example'],cwd=repo,text=True)
        self.assertEqual(shown,'EXAMPLE_KEY=2')
    def test_takeout_single_json_html_and_bearer_redaction(self):
        harvester=module('harvester','archive/chat_harvester.py')
        jfile=self.base/'MyActivity.json'
        jfile.write_text(json.dumps([{'title':'Prompted test Authorization: Bearer secretToken123456','time':'2026-12-01T10:00:00Z','safeHtmlItem':[{'html':'<p>reply ok</p>'}]}]),encoding='utf-8')
        recs=list(harvester.harvest_takeout(jfile,'desktop-win','WEB_ACC_01'))
        self.assertEqual(len(recs),2)
        self.assertNotIn('secretToken123456',recs[0]['text'])
        hfile=self.base/'MyActivity.html'
        hfile.write_text('<div class="content-cell">Prompted html question 2026-12-02</div>',encoding='utf-8')
        hrecs=list(harvester.harvest_takeout(hfile,'desktop-win','WEB_ACC_01'))
        self.assertEqual(len(hrecs),1)
        bad=self.base/'empty.txt'; bad.write_text('x',encoding='utf-8')
        with self.assertRaises(ValueError):
            list(harvester.harvest_takeout(bad,'desktop-win','WEB_ACC_01'))
    def test_codex_duplicate_text_without_native_id(self):
        harvester=module('harvester2','archive/chat_harvester.py')
        cdir=self.base/'codex_dup'
        cdir.mkdir()
        (cdir/'dup.jsonl').write_text(
            json.dumps({'type':'response_item','payload':{'type':'message','role':'user','content':[{'text':'继续'}]}})+'\n'+
            json.dumps({'type':'response_item','payload':{'type':'message','role':'user','content':[{'text':'继续'}]}})+'\n',
            encoding='utf-8'
        )
        recs=list(harvester.harvest_codex(cdir,'desktop-win'))
        self.assertEqual(len(recs),2)
        self.assertNotEqual(recs[0]['msg_uid'],recs[1]['msg_uid'])
        ndjson=self.base/'dup.ndjson'
        harvester.write_records(iter(recs),ndjson,[cdir])
        db=fts.init_db(self.base/'dup.db'); self.addCleanup(db.close)
        self.assertEqual(fts.ingest_jsonl(db,ndjson)['inserted'],2)
        self.assertEqual(fts.ingest_jsonl(db,ndjson)['inserted'],0)

if __name__=='__main__': unittest.main()
