"""从逐笔成交里找"同一钱包在 WIN 秒内买齐所有存活结果的 YES"的整套，按现行手续费算净成本，并用真实结算结果计兑付。"""
import json,sys
from collections import defaultdict
from datetime import datetime,timezone
def ts(s):
    if not s: return None
    s=s.replace(' ','T').replace('Z','+00:00')
    if s.endswith('+00'): s+=':00'
    if '.' in s:
        a,b=s.split('.',1); z=b[b.index('+'):] if '+' in b else '+00:00'; s=a+z
    return datetime.fromisoformat(s).timestamp()
def sets(x,WIN=60,feemin=0.04):
    mk=x['mk']; N=len(mk); cl=[ts(m['closed']) or 9e12 for m in mk]; stt=[ts(m['start']) or 0 for m in mk]
    end=ts(x['end']); final=max(c for c in cl if c<9e12) if any(c<9e12 for c in cl) else end
    W=defaultdict(list)
    for w,i,s,p,t in x['tr']: W[w].append((t,i,s,p))
    out=[]
    for w,L in W.items():
        if len({i for _,i,_,_ in L})<min(3,N): continue
        L.sort(); a=0
        while a<len(L):
            t0=L[a][0]; b=a; sh=defaultdict(float); no=defaultdict(float)
            while b<len(L) and L[b][0]<=t0+WIN: _,i,s,p=L[b]; sh[i]+=s; no[i]+=s*p; b+=1
            alive=[i for i in range(N) if cl[i]>t0+WIN]
            if len(alive)>=3 and all(sh.get(i,0)>0 for i in alive):
                q=min(sh[i] for i in alive); px=[no[i]/sh[i] for i in alive]
                rate=[max(mk[i]['fee'] or 0,feemin) for i in alive]
                gross=sum(px); net=gross+sum(r*p*(1-p) for r,p in zip(rate,px))
                pay=sum((mk[i]['pay'] or 0) for i in alive)
                out.append(dict(id=x['id'],t=x['t'],tag=x['tag'],w=w,ts=t0,n=len(alive),q=q,gross=gross,net=net,pay=pay,days=max(((end or final)-t0)/86400,.02),rdays=max((final-t0)/86400,.02),pxs=px))
                a=b
            else: a+=1
    return out
if __name__=='__main__':
    L=[json.loads(l) for l in open(sys.argv[1],encoding='utf-8')]
    S=[s for x in L for s in sets(x)]
    print('events',len(L),'full-set buys',len(S),'events with sets',len({s['id'] for s in S}))
    print('gross<1:',sum(s['gross']<1 for s in S),'net<1:',sum(s['net']<1 for s in S),'net edge>=1.5% & q>=5:',sum(s['net']<=.985 and s['q']>=5 for s in S))
    print('payout values',{round(s['pay'],2) for s in S})
    for s in sorted(S,key=lambda s:s['net'])[:12]: print(f"{s['t'][:44]:44} n={s['n']} q={s['q']:.1f} gross={s['gross']:.3f} net={s['net']:.3f} pay={s['pay']} days={s['days']:.1f}")
