"""Offline calibration on current manual groups; never updates groups or source photos."""
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import numpy as np
from app import image_tool as images, image_features as features, image_similarity_settings as settings, image_similarity as similarity
from analyze_image_groups import prf

EXCLUDE = ('IMG_5912','IMG_5626_00001')


def excluded(group):
    # Exclude the entire group if its name/head matches, not individual members only.
    names=[Path(str(group.get(key,''))).stem.upper() for key in ('first','name')]
    return any(name==prefix or name.startswith(prefix+'_') for name in names for prefix in EXCLUDE)


def metrics(matrix,global_scores,weights,cut,ratio,threshold):
    n=matrix.shape[-1]
    thresholds=np.broadcast_to(np.asarray(cut,dtype=float),(n,))
    valid=matrix>=np.maximum(thresholds[:,None],thresholds[None,:])
    filtered=np.where(valid,matrix,0)
    aligned=np.diagonal(filtered,axis1=-2,axis2=-1).mean(-1)
    coverage=(filtered.max(-1).mean(-1)+filtered.max(-2).mean(-1))/2
    support=np.minimum(valid.any(-1).mean(-1),valid.any(-2).mean(-1))
    scores=weights['global_weight']*global_scores+weights['aligned_weight']*aligned+weights['coverage_weight']*coverage
    return scores, (support+1e-8>=ratio)&(scores>=threshold)


def main():
    parameters=settings.load();base=images.root()
    with sqlite3.connect('file:'+images.DB_FILE.as_posix()+'?mode=ro',uri=True) as db:
        record=json.loads(db.execute("SELECT data FROM records WHERE root=? AND kind='similarity' ORDER BY rowid DESC LIMIT 1",(str(base),)).fetchone()[0])
        indexed={rel:json.loads(data) for rel,data in db.execute('SELECT path,data FROM images WHERE root=?',(str(base),))}
    omitted=[g for g in record['groups'] if excluded(g)]
    groups=[g for g in record['groups'] if not excluded(g) and (g.get('method')=='manual' or g['state']=='confirmed')]
    rows=[]
    for gi,g in enumerate(groups):
        for rel in g['paths']:
            path=images.resolve(base,rel,file=True);stamp=images.fingerprint(path)
            if stamp!=g['fingerprints'][rel]:raise ValueError('Manual label file changed: '+rel)
            value=features.descriptor(path,stamp,parameters['grid_size'],parameters['inference_batch'])
            rows.append((rel,gi,value))
    values=np.array([r[2] for r in rows]);labels=np.array([r[1] for r in rows]);a,b=np.triu_indices(len(rows),1);same=labels[a]==labels[b]
    matrix=values[a,1:,:]@np.swapaxes(values[b,1:,:],-1,-2)
    global_scores=(values[a,0,:]*values[b,0,:]).sum(-1)
    diag=np.diagonal(matrix,axis1=-2,axis2=-1)
    summary=lambda x:{str(p):round(float(np.percentile(x,p)),4) for p in [10,25,50,75,90]}
    per_tile=[]
    for i in range(diag.shape[-1]):
        candidates=[]
        for t in np.arange(.2,.81,.01):
            stat=prf(same,diag[:,i]>=t);candidates.append((stat['f1'],float(t),stat))
        _,cut,stat=max(candidates,key=lambda v:v[0])
        per_tile.append(dict(tile=i+1,same=summary(diag[same,i]),different=summary(diag[~same,i]),diagnostic_cut=round(cut,2),diagnostic=stat))
    raw=parameters['global_weight']*global_scores+parameters['aligned_weight']*diag.mean(-1)+parameters['coverage_weight']*(matrix.max(-1).mean(-1)+matrix.max(-2).mean(-1))/2
    trials=[]
    for cut in np.arange(.2,.76,.05):
        for ratio in [0,.22,.33,.44,.55,.66,.77]:
            score,pred=metrics(matrix,global_scores,parameters,cut,ratio,parameters['threshold'])
            trials.append(dict(block_threshold=round(float(cut),2),block_match_ratio=ratio,**prf(same,pred)))
    best=sorted(trials,key=lambda r:(r['f1'],r['precision'],-r['block_threshold']),reverse=True)
    recommended={**parameters,'block_threshold':.25,'block_match_ratio':.55,'block_thresholds':[]}
    _,recommend_pred=metrics(matrix,global_scores,parameters,.25,.55,parameters['threshold'])
    # Freeze whole groups across train/test; related photos never appear in both.
    group_ids=np.unique(labels);np.random.default_rng(42).shuffle(group_ids);folds=[]
    for held_out in np.array_split(group_ids,5):
        held=np.isin(labels,held_out);train=~held[a]&~held[b];test=held[a]&held[b]
        candidates=[]
        for cut in np.arange(.15,.61,.05):
            _,pred=metrics(matrix,global_scores,parameters,cut,.55,parameters['threshold'])
            stat=prf(same[train],pred[train]);candidates.append((stat['f1'],float(cut),pred))
        _,cut,pred=max(candidates,key=lambda r:r[0])
        folds.append(dict(held_groups=held_out.tolist(),chosen_threshold=round(cut,2),baseline=prf(same[test],raw[test]>=parameters['threshold']),block_gate=prf(same[test],pred[test])))
    def replay(p):
        heads=[];sums=[];centers=[];assignment=np.full(len(rows),-1)
        order=sorted(range(len(rows)),key=lambda i:(indexed[rows[i][0]]['date'],images.natural(rows[i][0])))
        for i in order:
            value=values[i];g,_=similarity.choose_group(value,np.asarray(heads),np.asarray(centers),p['threshold'],p)
            if g is None:
                g=len(heads);heads.append(value.copy());sums.append(value.copy());centers.append(value.copy())
            else:sums[g]+=value;centers[g]=features.normalize(sums[g])
            assignment[i]=g
        return dict(groups=len(heads),**prf(same,assignment[a]==assignment[b]))
    report=dict(snapshot_id=record['id'],parameters=parameters,excluded=[dict(id=g['id'],first=g['first'],photos=len(g['paths'])) for g in omitted],manual_groups=len(groups),photos=len(rows),positive_pairs=int(same.sum()),negative_pairs=int((~same).sum()),baseline_without_block_gate=prf(same,raw>=parameters['threshold']),recommended_parameters=recommended,recommended_pair_diagnostics=prf(same,recommend_pred),per_tile=per_tile,top_candidates=best[:15],group_disjoint_folds=folds,clustering_replay=dict(baseline=replay({**parameters,'block_threshold':0,'block_match_ratio':0,'block_thresholds':[]}),recommended=replay(recommended)),note='Exploratory photo-pair diagnostics, not labelled tile correspondences. Cross-group negatives are provisional. Same-sample candidate selection is not held-out accuracy; 5 group-disjoint folds evaluate threshold selection separately. The 55% coverage guard is a conservative five-of-nine initial rule, not a unique empirical optimum.')
    out=images.BASE.parent/'analysis'/'image-blocks-20261204';out.mkdir(parents=True,exist_ok=True)
    np.savez_compressed(out/'pairs.npz',matrix=matrix,global_scores=global_scores,values=values,labels=labels,a=a,b=b,paths=[r[0] for r in rows])
    (out/'calibration.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps(report,ensure_ascii=False,indent=2))


if __name__=='__main__':main()
