#!/usr/bin/env python3
"""Render project registry (JSON syntax is valid YAML)."""
import argparse, json
from pathlib import Path
ROOT=Path(__file__).resolve().parent.parent
def render(registry):
    rows=['# 项目控制台（生成文件）','','| ID | 名称 | 状态 | 隐私 | 执行节点 | 下一步 |','|---|---|---|---|---|---|']
    for item in registry['projects']:
        rows.append('| '+' | '.join(str(item.get(k,'')).replace('|','\\|').replace('\n',' ') for k in ('id','name','status','privacy','primary_exec','next_action'))+' |')
    return '\n'.join(rows)+'\n'
def main():
    p=argparse.ArgumentParser(description=__doc__); p.add_argument('--registry',type=Path,default=ROOT/'standards/projects_registry.example.yaml'); p.add_argument('--out',type=Path,default=ROOT/'standards/00_console.md'); a=p.parse_args()
    if a.out.is_symlink(): raise ValueError('output symlink rejected')
    a.out.write_text(render(json.loads(a.registry.read_text(encoding='utf-8'))),encoding='utf-8'); print('RENDERED',a.out)
if __name__=='__main__': main()
