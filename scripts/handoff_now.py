#!/usr/bin/env python3
"""Create an isolated-index WIP snapshot without changing the ordinary index."""
import argparse, datetime, json, os, pathlib, re, socket, subprocess, tempfile, urllib.request
def git(repo,*args,env=None):
    return subprocess.run(['git',*args],cwd=repo,env=env,check=True,capture_output=True,text=True,encoding='utf-8').stdout.strip()
def push_wip_snapshot(repo,host,branch,note,remote='origin',push=True):
    if not re.fullmatch(r'[A-Za-z0-9_-]+',host): raise ValueError('invalid host')
    ref=f'refs/wip/{host}/{branch}'; git(repo,'check-ref-format',ref)
    with tempfile.TemporaryDirectory() as d:
        env=dict(os.environ,GIT_INDEX_FILE=str(pathlib.Path(d)/'index'))
        head=git(repo,'rev-parse','HEAD'); git(repo,'read-tree',head,env=env)
        git(repo,'add','-A','--','.',':!.env',':!.env.*',':!*.key',':!*.pem',':!*secret*',':!*credential*',env=env)
        for item in git(repo,'ls-files','-z',env=env).split('\0'):
            name=pathlib.PurePosixPath(item).name.lower()
            if item and (name=='.env' or name.startswith('.env.') or name.endswith(('.key','.pem')) or 'secret' in name or 'credential' in name):
                git(repo,'rm','--cached','--ignore-unmatch','--',item,env=env)
        tree=git(repo,'write-tree',env=env)
        previous=subprocess.run(['git','rev-parse','--verify','--quiet',ref],cwd=repo,capture_output=True,text=True).stdout.strip()
        parents=['-p',head]+(['-p',previous] if previous and previous!=head else [])
        commit=git(repo,'commit-tree',tree,*parents,'-m','WIP: '+note)
        git(repo,'update-ref',ref,commit,previous or '0'*40)
        if push: git(repo,'push',remote,f'{ref}:{ref}')
        return ref,commit
def main():
    p=argparse.ArgumentParser(description=__doc__); p.add_argument('--repo',default='.'); p.add_argument('--host',default=socket.gethostname().split('.')[0].lower()); p.add_argument('--note',default='handoff'); p.add_argument('--next',default='review WIP'); p.add_argument('--remote',default='origin'); p.add_argument('--push',action='store_true',help='显式确认后才推送到远端仓库'); a=p.parse_args()
    repo=pathlib.Path(a.repo).resolve(); handoff=repo/'HANDOFF.md'
    if handoff.is_symlink(): raise ValueError('symlink rejected')
    # 先校验仓库至少存在 HEAD 与有效分支，绝不在失败前改动既有 HANDOFF.md
    branch=git(repo,'symbolic-ref','--short','HEAD')
    git(repo,'rev-parse','--verify','HEAD')
    old_content=handoff.read_text(encoding='utf-8') if handoff.exists() else None
    new_block=f'# Handoff\n\n- Time: {datetime.datetime.now().isoformat(timespec="seconds")}\n- Host: {a.host}\n- Branch: {branch}\n- Note: {a.note}\n- Next: {a.next}\n'
    if old_content and old_content.strip():
        new_block += f'\n---\n\n## Previous Handoff Snapshot\n\n{old_content.strip()}\n'
    handoff.write_text(new_block,encoding='utf-8')
    try:
        ref,commit=push_wip_snapshot(repo,a.host,branch,a.note,a.remote,a.push)
    except Exception:
        if old_content is None:
            if handoff.exists(): handoff.unlink()
        else:
            handoff.write_text(old_content,encoding='utf-8')
        raise
    result={'ref':ref,'commit':commit,'pushed':a.push}; print(json.dumps(result))
    url=os.getenv('DESK_WEBHOOK_URL')
    if url:
        req=urllib.request.Request(url,data=json.dumps(result).encode(),headers={'Content-Type':'application/json'},method='POST')
        with urllib.request.urlopen(req,timeout=5) as response: print('WEBHOOK_STATUS',response.status)
if __name__=='__main__': main()
