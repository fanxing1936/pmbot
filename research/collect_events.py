"""第 1 步：按类别抽样已结算的 negRisk 事件，并统计"所有结果都判 NO"的比例。用法：collect_events.py data/research/events.json"""
import sys,json,time; sys.path.insert(0,'src')
from concurrent.futures import ThreadPoolExecutor
from collections import Counter
import httpx
cl=httpx.Client(timeout=20,headers={"User-Agent":"pmbot-scanner/0.1"})
J=lambda v: json.loads(v) if isinstance(v,str) else (v or [])
T0=time.time()
def page(a):
    tag,off=a
    for i in range(2):
        if time.time()-T0>55: return None
        try:
            r=cl.get("https://gamma-api.polymarket.com/events",params={"closed":"true","limit":100,"offset":off,"tag_slug":tag,"order":"endDate","ascending":"false","end_date_max":"2026-12-20T00:00:00Z","end_date_min":"2025-06-01T00:00:00Z"})
            if r.status_code==200: return [slim(e) for e in r.json()]
        except Exception: pass
        time.sleep(.5)
    return None
def slim(e):
    if not(e.get('negRisk') or e.get('enableNegRisk')): return None
    ms=[m for m in e.get('markets') or []]
    pr=[]
    for m in ms:
        p=J(m.get('outcomePrices'))
        try: pr.append(float(p[0]))
        except Exception: pr.append(None)
    return dict(id=e['id'],t=e.get('title'),aug=bool(e.get('negRiskAugmented')) or any(m.get('negRiskOther') for m in ms),n=len(ms),pr=pr,res=[m.get('umaResolutionStatus') for m in ms],tags=[t.get('label') for t in e.get('tags') or []],names=[m.get('groupItemTitle') for m in ms],end=e.get('endDate'))
with ThreadPoolExecutor(5) as ex: ps=list(ex.map(page,[(t,o) for o in (0,100,200,300) for t in "economy finance politics pop-culture tech business weather science ai fed inflation tweets-markets movies crypto world elections".split()]))
evs={e['id']:e for p in ps if p for e in p if e}
print('pages ok',sum(p is not None for p in ps),'nonempty',sum(bool(p) for p in ps),'negrisk',len(evs),f'{time.time()-T0:.0f}s')
json.dump(list(evs.values()),open(sys.argv[1],'w',encoding='utf-8'),ensure_ascii=False)
for aug in (False,True):
    c=Counter(); T={}
    ex=[]
    for e in evs.values():
        if e['aug']!=aug or e['n']<3 or None in e['pr']: continue
        s=sum(e['pr']); k='sum1' if abs(s-1)<.02 else 'all_no' if s<.02 else 'other'
        c[k]+=1
        c2=T.setdefault(e['tags'][0] if e['tags'] else '-',Counter()); c2[k]+=1
        if k!='sum1': ex.append((k,round(s,2),e['n'],e['t'][:60],e['end'][:10]))
    print('augmented' if aug else 'fixed',dict(c))
    if not aug:
        for x in ex[:40]: print('   ',x)

    if not aug: print({k:dict(v) for k,v in sorted(T.items(),key=lambda x:-sum(x[1].values()))[:15]})
