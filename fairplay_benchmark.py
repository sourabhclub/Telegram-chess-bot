"""Offline evaluation for Chess Arena screening, no live bot or account actions.

Input JSONL: one result per distinct account/game with:
  label: "human" or "assisted" (externally verified), account: pseudonymous ID,
  split: "reference" or "holdout", rating: pregame Elo, control: "5+0",
  positions, matches, complex_positions, complex_matches, mean_cp_loss, coverage.
Only use consented/authorized datasets. Keep raw identities out of input.
Build empirical reference on HUMAN reference games. Evaluate holdout with disjoint players.
No synthetic fixtures or pre-release self-play produce real-world accuracy claims.
"""
import argparse,json,math,statistics,collections
from pathlib import Path

def category(control):
    m,i=map(int,control.split('+'))
    t=m*60+40*i
    return 'bullet' if t<180 else 'blitz' if t<600 else 'rapid' if t<1800 else 'classical'

def bucket(rating,control):
    return f'{category(control)}:{int(rating)//200*200}'

def features(row):
    n=int(row['positions']);cn=int(row['complex_positions'])
    if n<12 or cn<5 or float(row['coverage'])<.70:return None
    m=int(row['matches']);cm=int(row['complex_matches']);loss=float(row['mean_cp_loss'])
    if not (0<=m<=n and 0<=cm<=cn<=n and 0<=loss<=2000):raise ValueError('Invalid screening metrics')
    return (m/n,cm/cn,loss)

def build(rows,min_group=100):
    refs=collections.defaultdict(list);groups=collections.defaultdict(set)
    for r in rows:
        if r['split']!='reference' or r['label']!='human':continue
        f=features(r)
        if f is not None:
            k=bucket(r['rating'],r['control']);refs[k].append(f);groups[k].add(r['account'])
    # Minimum independent players and observations to avoid misleading tails.
    return {'version':'arena-screen-v1','buckets':{k:{'n':len(v),'accounts':len(groups[k]),'samples':v}
             for k,v in refs.items() if len(v)>=min_group and len(groups[k])>=30}}

def assess(row,reference):
    f=features(row)
    group=reference.get('buckets',{}).get(bucket(row['rating'],row['control']),{})
    samples=group.get('samples',[])
    if f is None or len(samples)<100 or group.get('accounts',0)<30:return None
    # Empirical joint-tail: strong matching, strong hard-position matching, and
    # low loss together. A descriptive rarity, NOT a probability of cheating.
    extreme=sum(a>=f[0] and b>=f[1] and c<=f[2] for a,b,c in samples)
    return (extreme+1)/(len(samples)+1)

def benchmark(rows,reference):
    counts=collections.Counter()
    for r in rows:
        if r['split']!='holdout':continue
        tail=assess(r,reference)
        label=r['label']
        if tail is None:counts[label+'_insufficient']+=1;continue
        counts[label+'_screened']+=1
        if tail<=.01:counts[label+'_candidate']+=1
    return dict(counts)

def main():
    p=argparse.ArgumentParser();p.add_argument('input',type=Path);p.add_argument('reference_output',type=Path);args=p.parse_args()
    rows=[json.loads(l) for l in args.input.read_text().splitlines() if l.strip()]
    for r in rows:
        if r['label'] not in ('human','assisted') or r['split'] not in ('reference','holdout') or not str(r['account']).strip():
            raise ValueError('Invalid labels, split or pseudonymous account')
    ref_accounts={r['account'] for r in rows if r['split']=='reference'}
    held={r['account'] for r in rows if r['split']=='holdout'}
    if ref_accounts&held:raise ValueError('Reference and holdout must not share accounts')
    ref=build(rows)
    args.reference_output.write_text(json.dumps(ref,separators=(',',':')))
    print(json.dumps({'buckets':len(ref['buckets']),'holdout':benchmark(rows,ref),
          'warning':'Candidate rates are descriptive, require representative labeled data, and never authorize automatic bans.'},indent=2))

if __name__=='__main__':main()
