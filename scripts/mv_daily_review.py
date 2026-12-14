#!/usr/bin/env python3
"""Generate a separate review from inbox metadata; never write to the vault."""
import argparse, hashlib, json, os, pathlib, tempfile, urllib.request
def generate(vault, baseline=None):
    baseline = baseline or {}
    rows=['# Memory Vault 审阅单','','只读来源；敏感内容不导出。请人工查看原文并决定是否合并。','']
    inbox=vault/'inbox'
    if inbox.is_dir():
        for f in sorted(inbox.rglob('*.md')):
            if f.is_symlink(): continue
            rel=f.relative_to(vault).as_posix()
            digest=hashlib.sha256(f.read_bytes()).hexdigest()
            if baseline.get(rel) == digest: continue
            status='已变更' if rel in baseline else '新文件或未比较'
            rows.append(f'- [ ] `{rel}` — {status}；[P2 正文已隐藏；本地人工审阅]')
    for rel in sorted(set(baseline) - {f.relative_to(vault).as_posix() for f in inbox.rglob('*.md') if not f.is_symlink()}):
        rows.append(f'- [ ] `{rel}` — 已删除；请人工核查')
    return '\n'.join(rows)+'\n'
def atomic_write(path,content):
    if path.is_symlink(): raise ValueError('symlink rejected')
    path.parent.mkdir(parents=True,exist_ok=True)
    fd,name=tempfile.mkstemp(dir=path.parent,prefix='.review-')
    try:
        with os.fdopen(fd,'w',encoding='utf-8',newline='\n') as f: f.write(content); f.flush(); os.fsync(f.fileno())
        os.replace(name,path)
    finally:
        if os.path.exists(name): os.unlink(name)
def main():
    p=argparse.ArgumentParser(description=__doc__); p.add_argument('--vault',type=pathlib.Path,required=True); p.add_argument('--out-dir',type=pathlib.Path,required=True); p.add_argument('--push-url',default=os.getenv('MV_REVIEW_PUSH_URL','')); p.add_argument('--baseline',type=pathlib.Path,help='optional JSON mapping of relative paths to SHA-256'); p.add_argument('--write-baseline',type=pathlib.Path,help='explicitly save current baseline outside vault'); a=p.parse_args()
    vault=a.vault.resolve(strict=True); out=a.out_dir.resolve()
    if out==vault or out.is_relative_to(vault): raise ValueError('output must be outside vault')
    baseline=json.loads(a.baseline.read_text(encoding='utf-8')) if a.baseline else {}
    atomic_write(out/'review.md',generate(vault,baseline)); print('REVIEW_WRITTEN')
    if a.write_baseline:
        target=a.write_baseline.resolve()
        if target==vault or target.is_relative_to(vault): raise ValueError('baseline must be outside vault')
        inbox=vault/'inbox'
        snapshot={f.relative_to(vault).as_posix():hashlib.sha256(f.read_bytes()).hexdigest() for f in inbox.rglob('*.md') if not f.is_symlink()}
        atomic_write(target,json.dumps(snapshot,ensure_ascii=False,indent=2)+'\n')
    if a.push_url:
        req=urllib.request.Request(a.push_url,data=json.dumps({'review_ready':True}).encode(),headers={'Content-Type':'application/json'},method='POST')
        with urllib.request.urlopen(req,timeout=5) as response: print('PUSH_STATUS',response.status)
if __name__=='__main__': main()
