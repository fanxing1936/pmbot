"""第 3 步：用真实成交过的整套套利回放新旧规则。前半段选参数，后半段验证，按事件自助抽样给置信区间。

局限：只包含别人已经抢到的机会（capture 是假设我们能抢到的比例）；不含腿不全的损失和提前止盈；按持有到结算计。
用法：backtest.py data/research/hist.jsonl
"""
import sys,json,random,statistics as S
from collections import Counter
from sets import sets
L=[json.loads(l) for l in open(sys.argv[1],encoding='utf-8')]
A=sorted((s for x in L for s in sets(x,10)),key=lambda s:s['ts']); A=[s for s in A if s['net']<1 and s['q']>=5]
def sim(A,*,mp,mu,lo,hi,maxn=2,bank=1800,cap=.3,seed=0,evx=.10):
    rnd=random.Random(seed); lim=.7*bank; live=[]; used=pnl=0.; n=0; cnt=Counter(); ex=Counter(); last={}
    for s in A:
        if live:
            for x in [x for x in live if x[0]<=s['ts']]: used-=x[1]; cnt[x[2]]-=1; ex[x[2]]-=x[1]; live.remove(x)
        r=rnd.random()
        e=1/s['net']-1
        if e<mp or r>cap: continue
        u=used/lim; h=lo+(hi-lo)*max(0,min(1,(u-.5)/.5))
        if (.998/s['net']-1)*365/s['days']<h or cnt[s['id']]>=maxn or s['ts']-last.get(s['id'],-1e9)<60: continue
        c=min(90,s['q']*s['net'],lim-used,evx*bank-ex[s['id']])
        if c<5*s['net'] or c*e<mu: continue
        used+=c; cnt[s['id']]+=1; ex[s['id']]+=c; last[s['id']]=s['ts']; n+=1; pnl+=c*(s['pay']/s['net']-1); live.append((s['ts']+s['rdays']*86400,c,s['id']))
    return n,pnl
ids=sorted({s['id'] for s in A}); mid=sorted(s['ts'] for s in A)[len(A)//2]; T=[s for s in A if s['ts']<mid]; V=[s for s in A if s['ts']>=mid]
print('events',len(L),'arb sets',len(A),'in',len(ids),'events; payout != 1:',sum(abs(s['pay']-1)>.01 for s in A))
by={}; [by.setdefault(s['id'],[]).append(s) for s in V]; ks=list(by); rnd=random.Random(1)
old=dict(mp=.015,mu=.5,lo=.15,hi=.15,maxn=2); m=lambda B,n=8,**k:S.mean(sim(B,seed=i,**k)[1] for i in range(n))
new=dict(mp=.015,mu=.3,lo=.15,hi=.50,maxn=5)
print('old = 0.7.0 rules, new = 5/event, $0.3, 15->50%')
for bank in (1800,600,300):
    for cap in (.1,.3,.6): print(f'  bank {bank:4} capture {cap:.0%}: train {m(T,bank=bank,cap=cap,**old):7.2f} -> {m(T,bank=bank,cap=cap,**new):7.2f} | test {m(V,bank=bank,cap=cap,**old):7.2f} -> {m(V,bank=bank,cap=cap,**new):7.2f}')
print('upper hurdle, bank 600/300 train|test:')
for hi in (.15,.30,.50,1.0): k={**new,'hi':hi}; print(f'  15->{hi:.0%}:',' '.join(f'{m(B,bank=b,**k):7.2f}' for b in (600,300) for B in (T,V)))
for nm,bank in (('1800',1800),('600',600)):
    d=[]
    for b in range(150):
        B=sorted(({**s,'id':f'{k}_{j}'} for j,k in enumerate(rnd.choices(ks,k=len(ks))) for s in by[k]),key=lambda s:s['ts']); d.append((sim(B,seed=b,bank=bank,**new)[1],sim(B,seed=b,bank=bank,**old)[1]))
    x=sorted(a-b for a,b in d); print(f'  bank {nm} test new-old mean {S.mean(x):.2f} CI ({x[3]:.2f}, {x[146]:.2f}); new pnl {S.mean(a for a,_ in d):.0f}')
