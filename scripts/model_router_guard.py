#!/usr/bin/env python3
"""Fail-closed model selection; the caller must enforce the result."""
import argparse, json, os
from pathlib import Path
import urllib.parse, urllib.request
RANK = {'P0': 0, 'P1': 1, 'P2': 2, 'P3': 3}
def load(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))
def local_url(url, allowed):
    try:
        u = urllib.parse.urlsplit(url)
        return bool(u.scheme in ('http','https') and u.hostname and not u.username and not u.password and u.hostname.lower() in allowed and u.port != 0)
    except ValueError: return False
def probe(url):
    try:
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs): return None
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        with opener.open(url, timeout=2) as r: return 200 <= r.status < 400
    except Exception: return False
def resolve_route(role_name, privacy, roles, models, probe_fn=probe, allowed_hosts=None):
    if privacy not in RANK: return {'decision':'ERROR_INVALID_PRIVACY'}
    if privacy == 'P3': return {'decision':'BLOCK_P3_NEVER_SEND_TO_LLM'}
    if role_name not in roles: return {'decision':'ERROR_UNKNOWN_ROLE'}
    role=roles[role_name]
    local=privacy == 'P2' or role.get('local_only') is True
    hosts={h.strip().lower() for h in (allowed_hosts if allowed_hosts is not None else os.getenv('ALLOWED_LOCAL_HOSTS','127.0.0.1,localhost,::1').split(',')) if h.strip()}
    for mid in [role.get('primary_model'), *role.get('fallback_models',[])]:
        m=models.get(mid,{})
        if m.get('max_privacy') not in RANK or RANK[m['max_privacy']] < RANK[privacy]: continue
        endpoint,health=m.get('endpoint',''),m.get('health_url',m.get('endpoint',''))
        if local and (m.get('locality') != 'local' or not local_url(endpoint,hosts) or not local_url(health,hosts)): continue
        if probe_fn(health): return {'decision':'ALLOW','selected':mid,'endpoint':endpoint}
    return {'decision':'QUEUE_LOCAL_WAIT' if local else 'NO_AVAILABLE_MODEL'}
def main():
    root=Path(__file__).resolve().parent.parent
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--role',required=True); p.add_argument('--privacy',choices=RANK,default='P1')
    p.add_argument('--roles',default=str(root/'models/roles.yaml')); p.add_argument('--models',default=str(root/'models/models.example.yaml'))
    p.add_argument('--allowed-local-hosts',default=os.getenv('ALLOWED_LOCAL_HOSTS','127.0.0.1,localhost,::1'))
    a=p.parse_args()
    result=resolve_route(a.role,a.privacy,load(a.roles)['roles'],load(a.models)['models'],allowed_hosts=a.allowed_local_hosts.split(','))
    print(json.dumps(result,ensure_ascii=False,indent=2))
    return 0 if result['decision']=='ALLOW' else 2
if __name__=='__main__': raise SystemExit(main())
