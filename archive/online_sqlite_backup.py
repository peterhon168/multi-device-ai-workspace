#!/usr/bin/env python3
"""Create an online consistent SQLite backup without opening the source writable."""
import argparse, pathlib, sqlite3
def backup(src,dst):
    src=src.resolve(strict=True); dst=dst.resolve()
    if src==dst or dst.exists(): raise ValueError('destination exists or equals source')
    dst.parent.mkdir(parents=True,exist_ok=True)
    with sqlite3.connect(src.as_uri()+'?mode=ro',uri=True) as source:
        with sqlite3.connect(str(dst)) as target:
            source.backup(target,pages=100,sleep=0.05)
            result=target.execute('PRAGMA integrity_check').fetchone()[0]
            if result!='ok': raise RuntimeError(result)
    return result
def main():
    p=argparse.ArgumentParser(description=__doc__); p.add_argument('--src',required=True,type=pathlib.Path); p.add_argument('--out',required=True,type=pathlib.Path); a=p.parse_args()
    print('BACKUP_INTEGRITY',backup(a.src,a.out))
if __name__=='__main__': main()
