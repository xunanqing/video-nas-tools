"""Offline parameter/scale audit. Never scans into app results or edits photos."""
import argparse
import copy
import json
import os
import sys
from collections import Counter
from pathlib import Path

os.environ['OPENBLAS_NUM_THREADS'] = '1'
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import numpy as np
import study_recent_groups as old
from analyze_image_groups import prf
from app import image_features as features, image_matching as production

OUT = Path('.workbuddy/analysis/reviewed-scale-20261207')


class Audit(old.Experiment):
    def __init__(self, folder):
        old.OUT = folder
        super().__init__()
        colors = np.load(folder/'color.npz')['values']
        self.color = colors[:,1] @ colors[:,1].T
        regions=np.load(folder/'scale-windows.npz')['values'] if (folder/'scale-windows.npz').exists() else self.values[:,1:]
        self.windows=regions
        cross = np.einsum('id,jkd->ijk', self.values[:,0], regions)
        self.scale = np.maximum(cross.max(-1), cross.max(-1).T)

    def replay(self, p, indices=None, details=False):
        ix = np.arange(len(self.values)) if indices is None else np.array(sorted(indices))
        full, central, edge, shift = self.matrices(p)
        cuts = np.array(p['block_thresholds'])[features.center_indices(16)]
        hits = central + 1e-7 >= np.maximum(cuts, p['center_block_threshold'])
        count = hits.sum(-1)
        middle = np.where(hits,central,0).sum(-1)/np.maximum(count,1)
        heads=[];last_seen=[];assigned=np.full(len(self.values),-1);previous=None;events=[]
        for position,i in enumerate(ix):
            selected=None;rule='new_group'
            if heads:
                h=np.array(heads);g=self.global_scores[i,h]
                safe=np.ones(len(h),dtype=bool)
                if p.get('candidate_lookback',0):safe &= position-np.array(last_seen)<=p['candidate_lookback']
                if p.get('color_guard'):safe &= self.color[i,h]+1e-7>=p['color_similarity_min']
                def best(scores,eligible):
                    values=np.where(eligible,scores,-np.inf)
                    return int(values.argmax()) if np.isfinite(values).any() else None
                if p['center_priority']:
                    selected=best(middle[i,h],safe&(count[i,h]>=p['center_min_matches']))
                    if selected is not None:rule='central'
                if selected is None and p['edge_priority']:
                    selected=best(edge[i,h],safe&(edge[i,h]+1e-7>=p['edge_threshold']))
                    if selected is not None:rule='perimeter'
                if selected is None and p['shift_priority'] and previous is not None:
                    gi=assigned[previous]
                    if safe[gi] and shift[i,previous]+1e-7>=p['shift_threshold']:selected=int(gi);rule='offset'
                if selected is None and p.get('scale_priority'):
                    eligible=safe&(g+1e-7>=p['scale_global_min'])&(self.scale[i,h]+1e-7>=p['scale_threshold'])&(self.scale[i,h]-g+1e-7>=p.get('scale_min_gain',0))
                    selected=best(self.scale[i,h],eligible)
                    if selected is not None:rule='scale'
                if selected is None and p['text_priority'] and self.texts[i]:
                    eligible=safe&(g+1e-7>=p['text_global_threshold'])
                    for gi in np.argsort(-g):
                        if eligible[gi] and self.texts[i]&self.texts[h[gi]]:selected=int(gi);rule='text';break
                if selected is None:
                    selected=best(full[i,h],safe&(full[i,h]+1e-7>=p['threshold']))
                    if selected is not None:rule='full_frame'
            reference=None if selected is None else heads[selected]
            if selected is None:selected=len(heads);heads.append(int(i));last_seen.append(position)
            last_seen[selected]=position
            assigned[i]=selected;previous=i
            events.append({'path':self.manifest['rows'][i]['path'],'reference':None if reference is None else self.manifest['rows'][reference]['path'],
                           'rule':rule,'wrong_anchor':reference is not None and bool(self.labels[i]!=self.labels[reference])})
        a,b=np.triu_indices(len(ix),1)
        result={'groups':len(heads),'photos':len(ix),**prf(self.labels[ix][a]==self.labels[ix][b],assigned[ix][a]==assigned[ix][b]),
                'rules':dict(Counter(e['rule'] for e in events)), 'wrong_anchor_by_rule':dict(Counter(e['rule'] for e in events if e['wrong_anchor']))}
        if details:result.update(assignments=assigned.tolist(),events=events)
        return result

    def parity(self,p):
        lookup={v.tobytes():i for i,v in enumerate(self.values)}
        full=self.matrices(p)[0];heads=[];last_seen=[];assigned=[]
        previous=None
        for i,value in enumerate(self.values):
            head_values=np.array([self.values[h] for h in heads])
            def fallback(v,h,c,threshold,parameters):
                ids=[lookup[x.tobytes()] for x in h];scores=full[i,ids]
                gi=int(scores.argmax()) if len(scores) and scores.max()+1e-7>=threshold else None
                return gi,0. if gi is None else float(scores[gi])
            gi,_,_=production.choose_recent(value,head_values,head_values,p['threshold'],p,fallback,position=i,last_seen=last_seen,
                previous=previous,text_loader=lambda:self.texts[i],head_text_loader=lambda j:self.texts[heads[j]],color_scores=self.color[i,heads],
                scale_loader=lambda:self.windows[i],head_scale_loader=lambda j:self.windows[heads[j]])
            if gi is None:gi=len(heads);heads.append(i);last_seen.append(i)
            last_seen[gi]=i
            assigned.append(gi);previous={'vector':value,'group_index':gi,'path':self.manifest['rows'][i]['path']}
        assert assigned==self.replay(p,details=True)['assignments'], 'Offline baseline differs from production rules'


def compare():
    e=Audit(OUT);p=e.manifest['parameters'];e.parity(p)
    groups=np.unique(e.labels);np.random.default_rng(20261208).shuffle(groups)
    held=groups[:max(1,len(groups)//3)];train=np.flatnonzero(~np.isin(e.labels,held));test=np.flatnonzero(np.isin(e.labels,held))
    previous=Audit(Path('.workbuddy/analysis/recent-manual-20261207'))
    previous.parity({**previous.manifest['parameters'],'color_guard':True,'color_similarity_min':.60})
    cases=[]
    def add(name,params):
        r={'name':name,'parameters':params,'train':e.replay(params,train),'holdout':e.replay(params,test),'all':e.replay(params,details=name=='baseline'),
           'previous':previous.replay(params)}
        cases.append(r)
        return r
    baseline=add('baseline',p)
    for key,values in [('color_similarity_min',[.45,.50,.55,.60,.65,.70,.75]),('threshold',[.40,.45,.50,.55,.60]),
                       ('center_block_threshold',[.55,.60,.65,.70]),('center_min_matches',[3,4,5]),
                       ('edge_threshold',[.85,.90,.93,.95]),('shift_threshold',[.85,.90,.93,.95]),('text_global_threshold',[.4,.5,.6,.7])]:
        for value in values:add(key+'_'+str(value),{**p,key:value})
    for key in ['center_priority','edge_priority','shift_priority','text_priority']:add('disable_'+key,{**p,key:False})
    for weights in [(.4,.3,.3),(.2,.5,.3),(.3,.2,.5),(.5,.25,.25)]:
        add('weights_'+str(weights),{**p,**dict(zip(['global_weight','aligned_weight','coverage_weight'],weights))})
    for block in range(16):
        for value in [.40,.60]:
            cuts=list(p['block_thresholds']);cuts[block]=value
            add(f'block_{block+1}_{value}',{**p,'block_thresholds':cuts})
    parameter_cases=list(cases)
    for edge in [.90,.93,.95]:
        for weights in [(.25,.40,.35),(.40,.30,.30),(.30,.20,.50)]:
            add('combined_'+str((edge,weights)),{**p,'edge_threshold':edge,**dict(zip(['global_weight','aligned_weight','coverage_weight'],weights))})
    for threshold in [.70,.75,.80,.85,.90,.93]:
        for global_min in [.50,.60,.65,.70]:
            for gain in [0,.03,.05,.10]:
                add(f'scale_{threshold}_{global_min}_{gain}',{**p,'scale_priority':True,'scale_threshold':threshold,'scale_global_min':global_min,'scale_min_gain':gain})
    # Select solely on new training groups; independent rows are reported afterwards.
    selected=max(cases,key=lambda r:(r['train']['f1'],r['train']['precision']))
    best_scale=max((r for r in cases if r['parameters'].get('scale_priority')),key=lambda r:(r['train']['f1'],r['train']['precision']))
    e.parity(best_scale['parameters']);previous.parity(best_scale['parameters'])
    base=e.replay(p,details=True);assign=np.array(base['assignments']);a,b=np.triu_indices(len(e.values),1)
    missed=(e.labels[a]==e.labels[b])&(assign[a]!=assign[b])
    order=np.argsort(-e.scale[a[missed],b[missed]])[:20]
    pairs=[]
    for k in order:
        first,second=int(a[missed][k]),int(b[missed][k])
        pairs.append({'first':e.manifest['rows'][first]['path'],'second':e.manifest['rows'][second]['path'],
                      'global':float(e.global_scores[first,second]),'scale':float(e.scale[first,second]),'body_color':float(e.color[first,second])})
    report={'snapshot_id':e.manifest['snapshot_id'],'scan_id':e.manifest['scan_id'],'photos':len(e.values),'groups':len(groups),
            'manual_photos':sum(r['manual'] for r in e.manifest['rows']),'holdout_groups':held.tolist(),
            'baseline':baseline,'selected':selected,'best_scale':best_scale,'best_parameter_only':max(parameter_cases,key=lambda r:(r['train']['f1'],r['train']['precision'])),
            'cases':cases,'missed_scale_pairs':pairs,'note':'Pair metrics, not per-photo accuracy. Thresholds selected on training groups only; holdout/previous batch are exploratory checks. No production parameters changed.'}
    manual=np.array([i for i,r in enumerate(e.manifest['rows']) if r['manual']])
    report['manual_baseline']=e.replay(p,manual)
    report['manual_selected']=e.replay(selected['parameters'],manual)
    (OUT/'scale-comparison.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    for r in [baseline,report['best_parameter_only'],selected]:print(r['name'], {key:{k:v for k,v in r[key].items() if k not in ['events','assignments']} for key in ['train','holdout','all','previous'] if key in r},flush=True)
    print('MISSED_SCALE',pairs[:6],flush=True)


def prepare_windows():
    from app import image_scale, image_tool as images
    import time
    root=images.root()
    with images.database() as db:
        actions=[json.loads(r[0]) for r in db.execute('SELECT a.data FROM actions a JOIN records r ON r.id=a.plan_id WHERE r.root=?',(str(root),))]
    links={(a['source'],a['fingerprint']):(a['destination'],a['output_fingerprint']) for a in actions if not a.get('undone') and a.get('output_fingerprint')}
    for folder in [OUT,Path('.workbuddy/analysis/recent-manual-20261207')]:
        m=json.loads((folder/'manifest.json').read_text(encoding='utf-8'));values=[];lineage=[];start=time.perf_counter()
        for i,row in enumerate(m['rows']):
            rel,fp=row['path'],row['fingerprint'];seen=set()
            while (rel,fp) not in seen:
                seen.add((rel,fp));path=root/rel
                if path.is_file() and images.fingerprint(path)==fp:break
                if (rel,fp) not in links:raise ValueError('Cannot resolve frozen photo: '+row['path'])
                rel,fp=links[rel,fp]
            else:raise ValueError('Cyclic photo lineage')
            values.append(image_scale.descriptor(path,fp,m['parameters']['inference_batch']))
            lineage.append({'original':row['path'],'current':rel,'fingerprint':fp})
            if (i+1)%25==0:print(folder.name,i+1,round(time.perf_counter()-start,1),flush=True)
        np.savez_compressed(folder/'scale-windows.npz',values=np.array(values))
        (folder/'scale-lineage.json').write_text(json.dumps({'version':image_scale.VERSION,'rows':lineage},ensure_ascii=False,indent=2),encoding='utf-8')


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--prepare-windows',action='store_true');args=parser.parse_args()
    if args.prepare_windows:prepare_windows()
    else:compare()
