#!/usr/bin/env python3
"""Create a minimal project directory without overwriting existing files."""
import argparse, pathlib, re, subprocess
def main():
    p=argparse.ArgumentParser(description=__doc__); p.add_argument('--id',required=True); p.add_argument('--name',required=True); p.add_argument('--dest',type=pathlib.Path,required=True); p.add_argument('--privacy',choices=['P0','P1','P2'],default='P1'); p.add_argument('--no-git',action='store_true'); a=p.parse_args()
    if not re.fullmatch(r'[A-Za-z0-9_-]+',a.id): p.error('invalid id')
    dest=a.dest/a.id; dest.mkdir(parents=True,exist_ok=False)
    (dest/'README.md').write_text(f'# {a.name}\n\nPrivacy: {a.privacy}\n',encoding='utf-8')
    (dest/'HANDOFF.md').write_text('# Handoff\n\n- Next: define scope\n',encoding='utf-8')
    if not a.no_git: subprocess.run(['git','init',str(dest)],check=True)
    print('CREATED',dest)
if __name__=='__main__': main()
