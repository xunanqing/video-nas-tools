"""Freeze the last scan's surviving manually reviewed labels; source media read-only."""
import argparse
import copy
import json
import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import numpy as np
from app import image_tool as images, image_features as features, image_ocr, image_similarity_settings as settings
from analyze_image_groups import prf

OUT=Path('.workbuddy/analysis/recent-manual-20261207')


def prepare():
    OUT.mkdir(parents=True,exist_ok=True);root=images.root()
    with images.database() as db:
        records=[json.loads(row[0]) for row in db.execute("SELECT data FROM records WHERE root=? AND kind='similarity' ORDER BY rowid DESC",(str(root),))]
        latest=records[0]
        scan_jobs=[json.loads(row[0]) for row in db.execute("SELECT data FROM records WHERE root=? AND kind='scan' ORDER BY rowid DESC",(str(root),))]
        source_ids=[job['similarity_id'] for job in scan_jobs if job.get('state')=='done' and job.get('similarity_id')]
        source=next((next(r for r in records if r['id']==sid) for sid in source_ids if any(r['id']==sid for r in records)),None)
        if source is None:raise ValueError('No completed scan snapshot found')
        indexed={path:(fp,json.loads(data)) for path,fp,data in db.execute('SELECT path,fingerprint,data FROM images WHERE root=?',(str(root),))}
    source_paths={path for group in source['groups'] if group['state']=='proposed' and group.get('method')!='manual' for path in group['paths']}
    rows=[];groups=[]
    for group in latest['groups']:
        members=[path for path in group['paths'] if path in source_paths]
        if not members:continue
        gid=len(groups);groups.append({'id':group['id'],'first':group['first'],'method':group.get('method'),'count':len(members)})
        for path in members:
            fp=images.fingerprint(root/path)
            if fp!=group['fingerprints'][path] or fp!=indexed[path][0]:raise ValueError('Frozen labels/file changed: '+path)
            rows.append({'path':path,'fingerprint':fp,'group':gid,'date':indexed[path][1]['date'],'manual':group.get('method')=='manual'})
    rows.sort(key=lambda r:(r['date'],images.natural(r['path'])))
    p=settings.load();values=[];texts=[];start=time.perf_counter()
    for index,row in enumerate(rows):
        values.append(features.descriptor(root/row['path'],row['fingerprint'],4,p['inference_batch']))
        texts.append(sorted(image_ocr.texts(root/row['path'],row['fingerprint'],p)))
        if (index+1)%25==0:print('PREPARE',index+1,len(rows),round(time.perf_counter()-start,1),flush=True)
    manifest={'snapshot_id':latest['id'],'scan_id':source['id'],'root':str(root),'source_photos':len(source_paths),'rows':rows,'groups':groups,'parameters':p,'texts':texts,'note':'Latest user-reviewed partition of surviving last-200 scan images. Untouched automatic groups are weaker labels; manual-only subset checked separately.'}
    (OUT/'manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2),encoding='utf-8')
    np.savez_compressed(OUT/'features.npz',values=np.array(values),labels=np.array([r['group'] for r in rows]))
    print('PREPARED',len(groups),len(rows),'manual',sum(r['manual'] for r in rows),'seconds',round(time.perf_counter()-start,1),flush=True)


class Experiment:
    def __init__(self):
        self.manifest=json.loads((OUT/'manifest.json').read_text(encoding='utf-8'));d=np.load(OUT/'features.npz')
        self.values=d['values'];self.labels=d['labels'];self.texts=[set(t) for t in self.manifest['texts']]
        n,k,dim=self.values[:,1:].shape;flat=self.values[:,1:].reshape(-1,dim)
        self.raw=(flat@flat.T).reshape(n,k,n,k).transpose(0,2,1,3)
        self.global_scores=self.values[:,0]@self.values[:,0].T
        self.cache={};self.trials=0

    def matrices(self,p):
        n=len(self.values)
        cuts=tuple(p['block_thresholds']);key=(cuts,p['global_weight'],p['aligned_weight'],p['coverage_weight'],p['block_match_ratio'],p.get('patch_min_matches',1),p.get('spatial_radius',0))
        if key not in self.cache:
            if len(self.cache)>5:self.cache.clear()
            valid=self.raw>=np.maximum(np.array(cuts)[:,None],np.array(cuts)[None,:]);filtered=np.where(valid,self.raw,0)
            aligned=np.diagonal(filtered,axis1=-2,axis2=-1).mean(-1)
            coverage=(filtered.max(-1).mean(-1)+filtered.max(-2).mean(-1))/2
            ratio=np.minimum(valid.any(-1).mean(-1),valid.any(-2).mean(-1))
            full=p['global_weight']*self.global_scores+p['aligned_weight']*aligned+p['coverage_weight']*coverage
            full=np.where(ratio+1e-8>=p['block_match_ratio'],full,-np.inf)
            ids=features.center_indices(16);central=np.diagonal(self.raw,axis1=-2,axis2=-1)[:,:,ids]
            edges=features.edge_indices(16)
            edge=np.where(valid[:,:,edges,:][:,:,:,edges],self.raw[:,:,edges,:][:,:,:,edges],-np.inf).max(axis=(-1,-2))
            shift=np.where(valid,self.raw,-np.inf).max(axis=(-1,-2))
            # Second distinct supporting patch for optional corroboration (no reuse of either tile).
            required=p.get('patch_min_matches',1)
            def distinct_strength(matrix):
                work=matrix.copy();strength=np.full(work.shape[:2],np.inf)
                for iteration in range(required):
                    pos=work.reshape(n,n,-1).argmax(-1);a,b=pos//work.shape[-1],pos%work.shape[-1]
                    peak=work[np.arange(n)[:,None],np.arange(n)[None,:],a,b];strength=np.minimum(strength,peak)
                    rr=np.arange(work.shape[-2])[None,None,:,None];cc=np.arange(work.shape[-1])[None,None,None,:]
                    work=np.where((rr==a[:,:,None,None])|(cc==b[:,:,None,None]),-np.inf,work)
                return strength
            if required>1:
                edge=distinct_strength(np.where(valid[:,:,edges,:][:,:,:,edges],self.raw[:,:,edges,:][:,:,:,edges],-np.inf))
                shift=distinct_strength(np.where(valid,self.raw,-np.inf))
            self.cache[key]=(full,central,edge,shift)
        return self.cache[key]

    def replay(self,p,indices,details=False):
        self.trials+=1;full,central,edge,shift=self.matrices(p)
        cuts=np.array(p['block_thresholds'])[features.center_indices(16)]
        hits=central+1e-7>=np.maximum(cuts,p['center_block_threshold'])
        count=hits.sum(-1);cs=np.where(hits,central,0).sum(-1)/np.maximum(count,1)
        heads=[];members=[];assigned=np.full(len(self.values),-1);previous=None;events=[]
        for i in sorted(indices):
            selected=None;rule='new_group';score=0
            if heads:
                h=np.array(heads);g=self.global_scores[i,h]
                # Optional full-frame safety gate shared by every shortcut, and fallback.
                safe=g+1e-7>=p.get('global_floor',0)
                if p.get('group_consistency',False):
                    safe &= np.array([min(self.global_scores[i,mem])>=p.get('global_floor',0) for mem in members])
                if p['center_priority']:
                    v=np.where((count[i,h]>=p['center_min_matches'])&safe,cs[i,h],-np.inf)
                    if np.isfinite(v).any():selected=int(np.argmax(v));rule='central';score=float(v[selected])
                if selected is None and p['edge_priority']:
                    v=np.where((edge[i,h]+1e-7>=p['edge_threshold'])&safe,edge[i,h],-np.inf)
                    if np.isfinite(v).any():selected=int(np.argmax(v));rule='perimeter';score=float(v[selected])
                if selected is None and p['shift_priority'] and previous is not None:
                    gi=assigned[previous]
                    if safe[gi] and shift[i,previous]+1e-7>=p['shift_threshold']:selected=int(gi);rule='offset';score=float(shift[i,previous])
                if selected is None and p['text_priority'] and self.texts[i]:
                    # Shared watermarks can optionally require visual agreement too.
                    eligible=safe&(g+1e-7>=p['text_global_threshold'])
                    if p.get('text_visual_floor',-1)>=0:eligible &= full[i,h]+1e-7>=p['text_visual_floor']
                    for gi in np.argsort(-g):
                        if eligible[gi] and self.texts[i]&self.texts[h[gi]]:selected=int(gi);rule='text';score=float(g[gi]);break
                if selected is None:
                    v=np.where(safe&(full[i,h]+1e-7>=p['threshold']),full[i,h],-np.inf)
                    if np.isfinite(v).any():selected=int(np.argmax(v));rule='full_frame';score=float(v[selected])
            ref=None if selected is None else heads[selected]
            if selected is None:selected=len(heads);heads.append(i);members.append([])
            members[selected].append(i);assigned[i]=selected;previous=i
            if ref is not None:events.append({'path':self.manifest['rows'][i]['path'],'reference':self.manifest['rows'][ref]['path'],'rule':rule,'score':score,'wrong_anchor':bool(self.labels[i]!=self.labels[ref])})
        ix=np.array(sorted(indices));a,b=np.triu_indices(len(ix),1)
        result={'groups':len(heads),'photos':len(ix),**prf(self.labels[ix][a]==self.labels[ix][b],assigned[ix][a]==assigned[ix][b]),'wrong_anchor_by_rule':dict(Counter(ev['rule'] for ev in events if ev['wrong_anchor']))}
        if details:result['events']=events;result['assignments']=assigned.tolist()
        return result


def compare():
    e=Experiment();base=e.manifest['parameters'];labels=np.unique(e.labels);np.random.default_rng(20261207).shuffle(labels)
    held=labels[:max(1,len(labels)//3)];train=np.where(~np.isin(e.labels,held))[0];test=np.where(np.isin(e.labels,held))[0];all_ix=np.arange(len(e.values))
    cases=[]
    def add(name,p):
        row={'name':name,'parameters':copy.deepcopy(p),'train':e.replay(p,train),'holdout':e.replay(p,test),'all':e.replay(p,all_ix,details=name=='current')};cases.append(row)
        print(name,{k:row['all'][k] for k in ['groups','precision','recall','f1','fp','fn','wrong_anchor_by_rule']},flush=True)
    add('current',base)
    for rule in ['center_priority','edge_priority','shift_priority','text_priority']:add('disable_'+rule,{**base,rule:False})
    for t in [.55,.60,.65,.70]:add('global_floor_'+str(t),{**base,'global_floor':t})
    for t in [.55,.60,.65]:add('total_threshold_'+str(t),{**base,'threshold':t})
    for t in [.65,.70,.75]:add('central_floor_'+str(t),{**base,'center_block_threshold':t})
    for count in [4,5]:add('central_count_'+str(count),{**base,'center_min_matches':count})
    for t in [.93,.95,.97]:add('patch_threshold_'+str(t),{**base,'edge_threshold':t,'shift_threshold':t})
    for t in [.60,.70,.80]:add('text_global_'+str(t),{**base,'text_global_threshold':t})
    for t in [.45,.50,.55]:add('text_visual_'+str(t),{**base,'text_visual_floor':t})
    add('two_patch_support',{**base,'patch_min_matches':2})
    p=copy.deepcopy(base)
    for name,changes in [
        ('global_floor',[{'global_floor':v} for v in [.50,.55,.60,.65,.70,.75,.80]]),
        ('threshold',[{'threshold':v} for v in [.50,.55,.60,.65,.70]]),
        ('center',[{'center_block_threshold':v,'center_min_matches':c} for v in [.60,.65,.70,.75] for c in [3,4,5]]),
        ('patch',[{'edge_threshold':v,'shift_threshold':v,'patch_min_matches':n} for v in [.90,.93,.95,.97] for n in [1,2]]),
        ('text',[{'text_global_threshold':v,'text_visual_floor':vf} for v in [.4,.6,.7,.8] for vf in [-1,.45,.5,.55]]),
        ('consistency',[{'group_consistency':True}])]:
        best=copy.deepcopy(p);stat=e.replay(p,train)
        for change in changes:
            trial={**p,**change};score=e.replay(trial,train)
            if (score['f1'],score['precision'])>(stat['f1'],stat['precision']):best,stat=copy.deepcopy(trial),score
        p=best;add('selected_'+name,p)
    manual_ix=np.array([i for i,r in enumerate(e.manifest['rows']) if r['manual']])
    report={'snapshot_id':e.manifest['snapshot_id'],'scan_id':e.manifest['scan_id'],'groups':len(labels),'photos':len(all_ix),'manual_photos':len(manual_ix),'holdout_groups':held.tolist(),'cases':cases,'manual_baseline':e.replay(base,manual_ix),'manual_selected':e.replay(p,manual_ix),'evaluations':e.trials,'note':'Training-group selection; same library holdout exploratory. Full 200 reviewed partition includes unchanged automatic groups as weaker labels. Pair scores are not per-photo accuracy.'}
    (OUT/'comparison.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print('DONE',e.trials,flush=True)


def color_features():
    from PIL import ImageOps
    from app.image_codecs import open_image
    m=json.loads((OUT/'manifest.json').read_text(encoding='utf-8'));root=Path(m['root']);values=[]
    for index,row in enumerate(m['rows']):
        path=root/row['path']
        if images.fingerprint(path)!=row['fingerprint']:raise ValueError('Source changed')
        with open_image(path) as image:
            rgb=ImageOps.exif_transpose(image).convert('RGB');w,h=rgb.size
            crops=[rgb,rgb.crop((w//4,h*15//100,w*3//4,h*85//100))];descriptors=[]
            for crop in crops:
                crop=crop.resize((128,128));hsv=np.asarray(crop.convert('HSV')).reshape(-1,3)
                hist=np.histogramdd(hsv,bins=(12,4,4),range=((0,256),(0,256),(0,256)))[0].ravel()
                descriptors.append(np.sqrt(hist/hist.sum()))
            values.append(descriptors)
        if images.fingerprint(path)!=row['fingerprint']:raise ValueError('Source changed')
        if (index+1)%25==0:print('COLOR',index+1,len(m['rows']),flush=True)
    np.savez_compressed(OUT/'color.npz',values=np.array(values,dtype=np.float32))


def learned_comparison():
    from analyze_image_groups import fit_pair_model,predict
    e=Experiment();base=e.manifest['parameters'];n=len(e.values)
    colors=np.load(OUT/'color.npz')['values'];full_color=colors[:,0]@colors[:,0].T;body_color=colors[:,1]@colors[:,1].T
    diag=np.diagonal(e.raw,axis1=-2,axis2=-1);center=diag[:,:,features.center_indices(16)]
    _,_,edge,shift=e.matrices(base)
    x=np.stack([e.global_scores,diag.mean(-1),(e.raw.max(-1).mean(-1)+e.raw.max(-2).mean(-1))/2,
        center.mean(-1),(center>=.6).mean(-1),np.sort(diag,axis=-1)[:,:,-4:].mean(-1),np.where(np.isfinite(edge),edge,0),np.where(np.isfinite(shift),shift,0),full_color,body_color],axis=-1)
    names=['global_dino','aligned_dino','coverage_dino','central_mean','central_hits_060','top4_aligned','edge_peak','patch_peak','full_color','body_color']
    groups=np.unique(e.labels);np.random.default_rng(20261207).shuffle(groups);held=groups[:len(groups)//3]
    train=np.where(~np.isin(e.labels,held))[0];test=np.where(np.isin(e.labels,held))[0]
    a,b=np.triu_indices(n,1);train_pairs=np.isin(a,train)&np.isin(b,train)
    model=fit_pair_model(x[a[train_pairs],b[train_pairs]],e.labels[a[train_pairs]]==e.labels[b[train_pairs]])
    probability=predict(model,x.reshape(-1,len(names))).reshape(n,n)
    def replay(matrix,indices,threshold):
        heads=[];assigned=np.full(n,-1)
        for i in sorted(indices):
            scores=matrix[i,heads];gi=int(np.argmax(scores)) if len(heads) and scores.max()>=threshold else None
            if gi is None:gi=len(heads);heads.append(i)
            assigned[i]=gi
        ix=np.array(sorted(indices));a,b=np.triu_indices(len(ix),1)
        return {'groups':len(heads),'photos':len(ix),**prf(e.labels[ix][a]==e.labels[ix][b],assigned[ix][a]==assigned[ix][b])}
    candidates=[(threshold,replay(probability,train,threshold)) for threshold in np.arange(.3,.951,.025)]
    threshold,stat=max(candidates,key=lambda t:(t[1]['f1'],t[1]['precision']))
    rows=[]
    for t in [.4,.5,.6,.7,.8,.9,float(threshold)]:rows.append({'threshold':t,'train':replay(probability,train,t),'holdout':replay(probability,test,t),'all':replay(probability,np.arange(n),t)})
    report={'feature_names':names,'model':{'mean':model[0].tolist(),'scale':model[1].tolist(),'beta':model[2].tolist()},'selected_threshold':float(threshold),'holdout_groups':held.tolist(),'rows':rows,'baseline_all':e.replay(base,np.arange(n)),'note':'Exploratory lightweight pair classifier; trained on group-disjoint training pairs, threshold chosen on training replay only; not a calibrated probability or a production model.'}
    # Color corroboration controls leave the original five rules intact.
    report['color_guards']=[]
    saved_global=e.global_scores.copy()
    for cutoff in [.4,.5,.6,.7,.8,.9]:
        modified=e.global_scores.copy();modified[body_color<cutoff]=-1;e.global_scores=modified
        p={**base,'global_floor':0}
        manual=np.array([i for i,r in enumerate(e.manifest['rows']) if r['manual']])
        report['color_guards'].append({'body_color_min':cutoff,'all':e.replay(p,np.arange(n)),'train':e.replay(p,train),'holdout':e.replay(p,test),'manual':e.replay(p,manual)})
    e.global_scores=saved_global
    # Pairwise out-of-fold scores exclude both endpoint groups from training.
    folds=np.array_split(groups,5);fold_of={int(g):i for i,fold in enumerate(folds) for g in fold}
    image_folds=np.array([fold_of[int(g)] for g in e.labels]);oof=np.zeros((n,n));oof_models=[]
    for first in range(5):
        for second in range(first,5):
            excluded={first,second};tr=np.where(~np.isin(image_folds,list(excluded)))[0]
            valid=np.isin(a,tr)&np.isin(b,tr)
            fitted=fit_pair_model(x[a[valid],b[valid]],e.labels[a[valid]]==e.labels[b[valid]])
            scores=predict(fitted,x.reshape(-1,len(names))).reshape(n,n)
            choices=[(t,replay(scores,tr,t)) for t in [.4,.5,.6,.7,.8,.9]]
            t,_=max(choices,key=lambda row:(row[1]['f1'],row[1]['precision']))
            mask=((image_folds[:,None]==first)&(image_folds[None,:]==second))|((image_folds[:,None]==second)&(image_folds[None,:]==first))
            oof[mask]=scores[mask]-t
            oof_models.append({'excluded_folds':sorted(excluded),'train_photos':len(tr),'threshold':t})
    report['pairwise_oof']={'all':replay(oof,np.arange(n),0),'manual':replay(oof,np.array([i for i,r in enumerate(e.manifest['rows']) if r['manual']]),0),'models':oof_models,'note':'Every pair score excludes both endpoint groups from fitting and threshold choice. Greedy replay across all 200 images; group-disjoint OOF is still not prospective validation.'}
    (OUT/'learned-comparison.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print('LEARNED',[(r['threshold'],r['train']['f1'],r['holdout']['f1'],r['all']) for r in rows],flush=True)
    print('COLOR GUARDS',report['color_guards'],flush=True)


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--prepare',action='store_true');parser.add_argument('--compare',action='store_true');parser.add_argument('--color',action='store_true');parser.add_argument('--learned',action='store_true');args=parser.parse_args()
    if args.prepare:prepare()
    if args.compare:compare()
    if args.color:color_features()
    if args.learned:learned_comparison()
