"""Multiple parameter controls on frozen confirmed labels, with a group-disjoint holdout."""
import argparse
import copy
import json
import sys
import time
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import numpy as np
from app import image_features as features, image_similarity as similarity
from analyze_image_groups import prf
from confirmed_parameter_study import OUT


class Experiment:
    def __init__(self,values,labels,times):
        self.values=values;self.labels=labels;self.times=times
        n,k,d=values[:,1:].shape
        flat=values[:,1:].reshape(-1,d)
        self.matrix=(flat@flat.T).reshape(n,k,n,k).transpose(0,2,1,3)
        self.global_scores=values[:,0]@values[:,0].T
        self.cache={}
        groups=np.unique(labels);np.random.default_rng(20261205).shuffle(groups)
        self.held_groups=groups[:max(1,len(groups)//3)]
        self.train=np.where(~np.isin(labels,self.held_groups))[0];self.test=np.where(np.isin(labels,self.held_groups))[0]
        self.trials=0

    def components(self,p):
        k=self.matrix.shape[-1];overrides=p.get('block_thresholds') or [None]*k
        cut=tuple(p['block_threshold'] if value is None else value for value in overrides)
        if cut not in self.cache:
            if len(self.cache)>10:self.cache.clear()
            mask=self.matrix>=np.maximum(np.array(cut)[:,None],np.array(cut)[None,:])
            filtered=np.where(mask,self.matrix,0)
            aligned=np.diagonal(filtered,axis1=-2,axis2=-1).mean(-1)
            coverage=(filtered.max(-1).mean(-1)+filtered.max(-2).mean(-1))/2
            support=np.minimum(mask.any(-1).mean(-1),mask.any(-2).mean(-1))
            self.cache[cut]=(aligned,coverage,support)
        return self.cache[cut]

    def replay(self,p,indices):
        self.trials+=1;heads=[];centers=[];sums=[];assigned=np.full(len(self.values),-1)
        order=sorted(indices,key=lambda i:(self.times[i],int(i)))
        if p['group_check']=='head':
            a,c,r=self.components(p)
            matrix=p['global_weight']*self.global_scores+p['aligned_weight']*a+p['coverage_weight']*c
            matrix=np.where(r+1e-8>=p['block_match_ratio'],matrix,-np.inf)
        for i in order:
            value=self.values[i]
            if p['group_check']=='head':
                scores=matrix[i,heads]
                g=int(np.argmax(scores)) if len(heads) and np.max(scores)>=p['threshold'] else None
            else:g,_=similarity.choose_group(value,self.values[heads],np.asarray(centers),p['threshold'],p)
            if g is None:
                g=len(heads);heads.append(i);sums.append(value.copy());centers.append(value.copy())
            else:sums[g]+=value;centers[g]=features.normalize(sums[g])
            assigned[i]=g
        a,b=np.triu_indices(len(indices),1)
        result=prf(self.labels[indices][a]==self.labels[indices][b],assigned[indices][a]==assigned[indices][b])
        return dict(groups=len(heads),photos=len(indices),**result)

    def tune(self,p,changes):
        best=copy.deepcopy(p);stat=self.replay(best,self.train)
        for change in changes:
            candidate={**p,**change};score=self.replay(candidate,self.train)
            if (score['f1'],score['precision'])>(stat['f1'],stat['precision']):best,stat=copy.deepcopy(candidate),score
        return best


def full():
    start=time.perf_counter();manifest=json.loads((OUT/'manifest.json').read_text(encoding='utf-8'))
    source=np.load(OUT/'full-grid3.npz');engine=Experiment(source['values'],source['labels'],[r['original_time'] for r in manifest['rows']])
    baseline=copy.deepcopy(manifest['parameters']);stages=[('current',baseline)]
    p=engine.tune(baseline,[dict(threshold=t) for t in [.3,.35,.4,.45,.5,.55,.6,.65,.7]])
    stages.append(('total_threshold',copy.deepcopy(p)));print('TUNED total',p['threshold'],flush=True)
    weights=[dict(global_weight=g/10,aligned_weight=a/10,coverage_weight=(10-g-a)/10) for g in range(11) for a in range(11-g)]
    p=engine.tune(p,weights);stages.append(('three_weights',copy.deepcopy(p)));print('TUNED weights',[p[k] for k in ['global_weight','aligned_weight','coverage_weight']],flush=True)
    p=engine.tune(p,[dict(block_thresholds=[t]*9) for t in [.1,.15,.2,.25,.3,.35,.4,.45,.5,.55]])
    stages.append(('uniform_block_control',copy.deepcopy(p)))
    p=engine.tune(p,[dict(block_match_ratio=r) for r in [.22,.33,.44,.55,.66,.77,.88,1.]])
    stages.append(('coverage_ratio',copy.deepcopy(p)));print('TUNED ratio',p['block_match_ratio'],flush=True)
    for iteration in range(2):
        for block in range(9):
            current=p['block_thresholds'][block];changes=[]
            for delta in [-.1,-.05,.05,.1]:
                cuts=list(p['block_thresholds']);cuts[block]=round(float(np.clip(current+delta,0,1)),2);changes.append(dict(block_thresholds=cuts))
            p=engine.tune(p,changes)
        print('TUNED tiles',iteration,p['block_thresholds'],flush=True)
    stages.append(('nine_independent_blocks',copy.deepcopy(p)))
    p=engine.tune(p,[dict(group_check=mode) for mode in ['head','both','center']]);stages.append(('group_check',copy.deepcopy(p)))
    report=dict(snapshot_id=manifest['snapshot_id'],excluded=manifest['excluded'],groups=len(manifest['groups']),photos=len(source['values']),training_groups=sorted(set(source['labels'][engine.train].tolist())),holdout_groups=engine.held_groups.tolist(),stages=[],trial_evaluations=engine.trials,note='Parameters selected using training groups only. Holdout groups share no photos or groups with training. Different accepted groups remain provisional negatives. Exploratory comparison, not guaranteed new-library accuracy.')
    for name,params in stages:
        report['stages'].append(dict(name=name,parameters=params,train=engine.replay(params,engine.train),holdout=engine.replay(params,engine.test),all=engine.replay(params,np.arange(len(source['values'])))))
        print('STAGE',name,report['stages'][-1]['holdout'],flush=True)
    controls={
        'threshold':[dict(threshold=t) for t in [.35,.4,.45,.5,.55,.6,.65]],
        'weights':[dict(global_weight=g,aligned_weight=a,coverage_weight=c) for g,a,c in [(.25,.4,.35),(.55,.15,.3),(.3,.5,.2),(.2,.6,.2),(.2,.2,.6),(1.,0.,0.),(0.,1.,0.),(0.,0.,1.)]],
        'coverage':[dict(block_match_ratio=r) for r in [.22,.33,.44,.55,.66,.77,.88,1.]],
        'group_check':[dict(group_check=mode) for mode in ['head','both','center']],
    }
    report['controls']={}
    for key,changes in controls.items():
        report['controls'][key]=[]
        for change in changes:
            candidate={**baseline,**change}
            report['controls'][key].append(dict(change=change,train=engine.replay(candidate,engine.train),holdout=engine.replay(candidate,engine.test)))
    report['individual_block_controls']=[]
    for tile in range(9):
        trials=[]
        for cutoff in [.15,.25,.35,.45]:
            cuts=list(baseline['block_thresholds']);cuts[tile]=cutoff
            candidate={**baseline,'block_thresholds':cuts}
            trials.append(dict(cutoff=cutoff,train=engine.replay(candidate,engine.train),holdout=engine.replay(candidate,engine.test)))
        report['individual_block_controls'].append(dict(tile=tile+1,trials=trials))
    # Legacy uniform value is inactive when all independent positions are explicitly filled.
    report['legacy_uniform_control']=[dict(value=t,holdout=engine.replay({**baseline,'block_threshold':t},engine.test)) for t in [.1,.25,.8]]
    report['trial_evaluations']=engine.trials
    report['seconds']=round(time.perf_counter()-start,2)
    (OUT/'parameter-comparison.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print('FULL DONE',report['seconds'],flush=True)


def grids():
    manifest=json.loads((OUT/'manifest.json').read_text(encoding='utf-8'));subset=json.loads((OUT/'subset.json').read_text())
    times=[manifest['rows'][i]['original_time'] for i in subset];report=[]
    params=manifest['parameters']
    for grid in [2,3,4]:
        data=np.load(OUT/f'subset-grid{grid}.npz');engine=Experiment(data['values'],data['labels'],times)
        p={**params,'grid_size':grid,'block_thresholds':[.25]*(grid*grid)}
        base=copy.deepcopy(p);p=engine.tune(p,[dict(threshold=t) for t in [.3,.35,.4,.45,.5,.55,.6,.65,.7]])
        report.append(dict(grid_size=grid,photos=len(data['values']),current=engine.replay(base,engine.test),tuned=engine.replay(p,engine.test),parameters=p))
        print(report[-1],flush=True)
    (OUT/'grid-comparison.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--full',action='store_true');parser.add_argument('--grids',action='store_true');args=parser.parse_args()
    if args.full:full()
    if args.grids:grids()
