"""采集已结算固定结果集事件的逐笔 YES 买入成交。第 2 步。用法：collect_trades.py data/research 秒数；可断点续采。"""
import sys,json,time,os,random,threading,hashlib; sys.path.insert(0,'src')
from concurrent.futures import ThreadPoolExecutor
import httpx
D,BUDGET=sys.argv[1],float(sys.argv[2]); MAXP=25
ev=[e for e in json.load(open(D+'/events.json',encoding='utf-8')) if not e['aug'] and e['n']>=3]
ev.sort(key=lambda e:hashlib.md5(str(e['id']).encode()).hexdigest())      # 固定的随机顺序：任何前缀都是随机样本
OUT=D+'/hist.jsonl'; done=set()
if os.path.exists(OUT):
    for l in open(OUT,encoding='utf-8'): done.add(json.loads(l)['id'])
cl=httpx.Client(timeout=15,headers={"User-Agent":"pmbot-scanner/0.1"},limits=httpx.Limits(max_connections=4))
T0=time.time(); lock=threading.Lock(); st=dict(req=0,fail=0,ev=0,tr=0); f=open(OUT,'a',encoding='utf-8')
def get(u,**p):
    for i in range(4):
        if time.time()-T0>BUDGET: return None
        try:
            st['req']+=1; r=cl.get(u,params=p)
            if r.status_code==200: return r.json()
            if r.status_code==429: time.sleep(2+i*2)
        except Exception: time.sleep(.3+random.random()*.4)
    st['fail']+=1; return None
J=lambda v: json.loads(v) if isinstance(v,str) else (v or [])
def one(e):
    if str(e['id']) in done or time.time()-T0>BUDGET-3: return
    g=get(f"https://gamma-api.polymarket.com/events/{e['id']}")
    if not g: return
    mk=[]; idx={}
    for m in g.get('markets') or []:
        t=J(m.get('clobTokenIds')); p=J(m.get('outcomePrices'))
        if len(t)!=2: return
        idx[t[0]]=len(mk); fs=m.get('feeSchedule') or {}
        mk.append(dict(n=m.get('groupItemTitle'),closed=m.get('closedTime'),start=m.get('startDate'),pay=float(p[0]) if p else None,fee=fs.get('rate') if m.get('feesEnabled') else 0,min=m.get('orderMinSize')))
    rows=[];cur=None;trunc=False
    for pg in range(MAXP):
        p=dict(event_id=e['id'],limit=1000,side='BUY')
        if cur: p['cursor']=cur
        d=get('https://data-api.polymarket.com/v2/trades',**p)
        if d is None: return
        for x in d['data']:
            i=idx.get(x['token_id'])
            if i is not None and x['side']=='BUY': rows.append((x['proxy_wallet'][:12],i,x['size'],x['price'],x['timestamp']))
        cur=(d.get('pagination') or {}).get('next_cursor')
        if not (d.get('pagination') or {}).get('has_more'): break
    else: trunc=True
    with lock:
        f.write(json.dumps(dict(id=str(e['id']),t=g.get('title'),end=g.get('endDate'),tag=(e['tags'] or ['-'])[0],mk=mk,tr=rows,trunc=trunc),ensure_ascii=False)+'\n'); f.flush(); st['ev']+=1; st['tr']+=len(rows)
with ThreadPoolExecutor(4) as ex: list(ex.map(one,ev))
f.close(); print(st,'total done',len(done)+st['ev'],'/',len(ev),f'{time.time()-T0:.0f}s')
