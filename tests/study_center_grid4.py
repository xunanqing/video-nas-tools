"""Frozen confirmed-group replay: distinct 16-position cutoffs and central shortcut."""
import copy
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import numpy as np
from app import image_features as features, image_tool as images
from compare_confirmed_parameters import Experiment
from analyze_image_groups import prf

OUT = Path('.workbuddy/analysis/center-grid4-20261205')


class CenterExperiment(Experiment):
    def score_matrix(self, p):
        a, c, r = self.components(p)
        score = p['global_weight'] * self.global_scores + p['aligned_weight'] * a + p['coverage_weight'] * c
        score = np.where(r + 1e-8 >= p['block_match_ratio'], score, -np.inf)
        edge_score=None
        if p.get('edge_priority'):
            ids=features.edge_indices(16);cuts=np.array(p['block_thresholds'])[ids]
            matrix=self.matrix[:,:,ids,:][:,:,:,ids]
            edge_score=np.where(matrix>=np.maximum(cuts[:,None],cuts[None,:]),matrix,-np.inf).max(axis=(-1,-2))
            score=np.where(edge_score>=p['edge_threshold'],np.maximum(edge_score,p['threshold']),score)
        if p.get('center_priority'):
            ids=features.center_indices(16);cuts=np.array(p['block_thresholds'])[ids]
            matrix=self.matrix[:,:,ids,:][:,:,:,ids]
            valid=matrix>=np.maximum(cuts[:,None],cuts[None,:]);filtered=np.where(valid,matrix,0)
            aligned=np.diagonal(filtered,axis1=-2,axis2=-1).mean(-1)
            coverage=(filtered.max(-1).mean(-1)+filtered.max(-2).mean(-1))/2
            central=(aligned+coverage)/2;support=np.diagonal(valid,axis1=-2,axis2=-1).mean(-1)
            passed=(central>=p['center_threshold'])&(support+1e-8>=p['center_match_ratio'])
            score=np.where(passed,np.maximum(central,p['threshold']),score)
        return score

    def replay(self, p, indices):
        self.trials+=1;matrix=self.score_matrix(p);heads=[];assigned=np.full(len(self.values),-1)
        # Frozen user configuration uses head checking. Preserve original chronological order.
        order=sorted(indices,key=lambda i:(self.times[i],images.natural(self.original_paths[i])))
        for i in order:
            scores=matrix[i,heads]
            g=int(np.argmax(scores)) if len(heads) and np.max(scores)>=p['threshold'] else None
            if g is None:g=len(heads);heads.append(i)
            assigned[i]=g
        a,b=np.triu_indices(len(indices),1)
        return dict(groups=len(heads),photos=len(indices),**prf(self.labels[indices][a]==self.labels[indices][b],assigned[indices][a]==assigned[indices][b]))


def main():
    m=json.loads((OUT/'manifest.json').read_text(encoding='utf-8'));data=np.load(OUT/'full-grid4.npz')
    e=CenterExperiment(data['values'],data['labels'],[r['original_time'] for r in m['rows']])
    e.original_paths=[r['lineage'][-1][0] for r in m['rows']]
    baseline={**m['parameters'],'center_priority':False,'center_threshold':.60,'center_match_ratio':.75,'edge_priority':False,'edge_threshold':.95}
    if baseline['group_check']!='head':raise ValueError('Study requires frozen head checking')
    stages=[]
    def record(name,p):
        row=dict(name=name,parameters=copy.deepcopy(p),train=e.replay(p,e.train),holdout=e.replay(p,e.test));stages.append(row)
        print(name,row['train'],row['holdout'],flush=True)
    record('current_uniform_025',baseline)
    patterns={
        'loose_center_strict_edges':[.40,.20,.20,.40,.40,.15,.15,.40,.45,.20,.20,.45,.45,.30,.30,.45],
        'strict_center_loose_edges':[.15,.35,.35,.15,.20,.45,.45,.20,.20,.40,.40,.20,.15,.30,.30,.15],
        'strong_middle_rows':[.35,.30,.30,.35,.40,.15,.15,.40,.40,.15,.15,.40,.35,.35,.35,.35],
        'row_gradient':[.35,.35,.30,.35,.30,.20,.15,.30,.30,.20,.20,.30,.45,.35,.30,.45],
    }
    for name,cuts in patterns.items():record(name,{**baseline,'block_thresholds':cuts})
    p=copy.deepcopy(baseline)
    # Three rounds, every one of the sixteen cells visited each round, training labels only.
    for round_number in range(3):
        for tile in range(16):
            changes=[]
            for cutoff in [.10,.15,.20,.25,.30,.35,.40,.45,.50]:
                cuts=list(p['block_thresholds']);cuts[tile]=cutoff;changes.append({'block_thresholds':cuts})
            p=e.tune(p,changes)
        record('independent_round_'+str(round_number+1),p)
    center_trials=[]
    best=copy.deepcopy(p);best_stat=e.replay(best,e.train)
    for cuts_name,cuts in [('current',baseline['block_thresholds']),('independent',p['block_thresholds'])]:
        for threshold in [.40,.45,.50,.55,.60,.65,.70,.75]:
            for ratio in [.50,.75,.875,1.]:
                candidate={**baseline,'block_thresholds':cuts,'center_priority':True,'center_threshold':threshold,'center_match_ratio':ratio}
                stat=e.replay(candidate,e.train)
                center_trials.append(dict(cuts=cuts_name,threshold=threshold,ratio=ratio,train=stat,holdout=e.replay(candidate,e.test)))
                if (stat['f1'],stat['precision'])>(best_stat['f1'],best_stat['precision']):best,best_stat=copy.deepcopy(candidate),stat
    record('training_selected_center',best)
    # Perimeter-only and coexistence controls, selected on training groups only.
    edge_trials=[];dual=copy.deepcopy(best);dual_stat=e.replay(dual,e.train)
    for mode in ['perimeter_only','center_and_perimeter']:
        for cutoff in [.80,.85,.90,.93,.95,.97,.99]:
            candidate={**(baseline if mode=='perimeter_only' else best),'center_priority':mode=='center_and_perimeter','edge_priority':True,'edge_threshold':cutoff}
            stat=e.replay(candidate,e.train)
            edge_trials.append(dict(mode=mode,threshold=cutoff,parameters=candidate,train=stat,holdout=e.replay(candidate,e.test)))
            if (stat['f1'],stat['precision'])>(dual_stat['f1'],dual_stat['precision']):dual,dual_stat=copy.deepcopy(candidate),stat
    record('training_selected_combined',dual)
    conservative={**p,'center_priority':True,'center_threshold':.65,'center_match_ratio':.75,'edge_priority':True,'edge_threshold':.95}
    record('conservative_test_preset_posthoc',conservative)
    # Validate the optimized offline matrix against production scoring on real cached descriptors.
    for params in [baseline,p,{**best,'center_priority':True},{**dual,'center_priority':True,'edge_priority':True},conservative]:
        matrix=e.score_matrix(params)
        for i in [0,31,120,210,329]:
            actual=features.scores(e.values[i],e.values,params)
            if not np.allclose(actual,matrix[i],atol=2e-6):raise AssertionError('Replay differs from production')
    report=dict(snapshot_id=m['latest_snapshot_id'],photos=len(e.values),groups=len(m['groups']),stages=stages,center_trials=center_trials,edge_trials=edge_trials,evaluations=e.trials,excluded=m['excluded'],training_groups=sorted(set(e.labels[e.train].tolist())),holdout_groups=e.held_groups.tolist(),note='Training-only coordinate search and shortcut selection; holdout observations exploratory. Different accepted groups are provisional negatives. No original/group writes.')
    report['matching_benchmark']=[]
    for name,params in [('baseline',baseline),('central_only',{**best,'center_priority':True,'edge_priority':False}),('both_rules',{**dual,'center_priority':True,'edge_priority':True})]:
        measurements=[]
        for repeat in range(3):
            start=time.perf_counter()
            for index in np.linspace(0,len(e.values)-1,20).astype(int):features.scores(e.values[index],e.values,params)
            measurements.append(time.perf_counter()-start)
        report['matching_benchmark'].append(dict(name=name,parameters=params,seconds=measurements,median_seconds=float(np.median(measurements)),note='20 fixed query images against all 330 cached descriptors; excludes inference and IO.'))
    (OUT/'comparison.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print('DONE',e.trials,flush=True)


if __name__=='__main__':main()
