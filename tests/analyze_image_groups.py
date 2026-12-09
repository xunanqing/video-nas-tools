"""Offline, read-only audit of a user's photo partition and cached features.

Run from repository root: python tests/analyze_image_groups.py
Outputs stay in ignored .workbuddy/analysis; never updates photos or app DB.
"""
import hashlib
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import numpy as np
from PIL import Image, ImageOps, ImageDraw, ImageFont
from app import image_tool as images
from app.image_codecs import open_image

OUT = images.BASE.parent / "analysis" / "image-groups-20261204"


def prf(y, pred):
    tp=int(np.sum(y & pred)); fp=int(np.sum(~y & pred)); fn=int(np.sum(y & ~pred))
    precision=tp/max(1,tp+fp); recall=tp/max(1,tp+fn)
    return dict(precision=round(precision,4),recall=round(recall,4),f1=round(2*precision*recall/max(1e-9,precision+recall),4),tp=tp,fp=fp,fn=fn)


def best_threshold(y, scores):
    candidates=np.linspace(float(scores.min()),float(scores.max()),161)
    return max(((prf(y,scores>=t),float(t)) for t in candidates),key=lambda r:r[0]["f1"])


def cosine_rows(a):
    a=np.asarray(a,dtype=np.float64)
    return a/np.maximum(np.linalg.norm(a,axis=1,keepdims=True),1e-9)


def fit_pair_model(x,y):
    mean=x.mean(0); scale=np.maximum(x.std(0),1e-5)
    z=np.column_stack([np.ones(len(x)),(x-mean)/scale])
    weight=np.where(y,len(y)/(2*max(1,y.sum())),len(y)/(2*max(1,(~y).sum())))
    beta=np.zeros(z.shape[1]); penalty=np.eye(len(beta))*3;penalty[0,0]=0
    for _ in range(30):
        probability=1/(1+np.exp(-np.clip(z@beta,-25,25)))
        variance=weight*np.maximum(probability*(1-probability),1e-6)
        step=np.linalg.solve(z.T@(variance[:,None]*z)+penalty,z.T@(weight*(y-probability))-penalty@beta)
        beta+=step
        if np.linalg.norm(step)<1e-6:break
    return mean,scale,beta


def predict(model,x):
    mean,scale,beta=model
    return 1/(1+np.exp(-np.clip(np.column_stack([np.ones(len(x)),(x-mean)/scale])@beta,-25,25)))


def main():
    OUT.mkdir(parents=True,exist_ok=True)
    base=images.root()
    with sqlite3.connect("file:"+images.DB_FILE.as_posix()+"?mode=ro",uri=True) as db:
        db.row_factory=sqlite3.Row
        db.execute("BEGIN")
        record=json.loads(db.execute("SELECT data FROM records WHERE root=? AND kind='similarity' ORDER BY rowid DESC LIMIT 1",(str(base),)).fetchone()[0])
        stored={row['path']:json.loads(row['data']) for row in db.execute('SELECT path,data FROM images WHERE root=?',(str(base),))}
        actions=[json.loads(row[0]) for row in db.execute("SELECT a.data FROM actions a JOIN records r ON r.id=a.plan_id WHERE r.root=?",(str(base),))]
        vectors={(row['path'],row['fingerprint'],row['signature']):np.frombuffer(row['data'],dtype=np.float32).copy() for row in db.execute('SELECT * FROM vectors')}
    signatures=sorted({key[2] for key in vectors})
    dino=next(s for s in signatures if s.startswith('image-similarity-dino-v1|'))
    clip=next((s for s in signatures if s.startswith('clip-vit')),None)
    links={(a['destination'],a['output_fingerprint']):(a['source'],a['fingerprint']) for a in actions if not a.get('undone') and a.get('output_fingerprint')}
    def lineage(rel,stamp):
        seen=set()
        while (rel,stamp) not in seen:
            seen.add((rel,stamp));yield rel,stamp
            if (rel,stamp) not in links:break
            rel,stamp=links[rel,stamp]
    def cached(rel,stamp,signature):
        for old,fp in lineage(rel,stamp):
            value=vectors.get((str(base/old),fp,signature))
            if value is not None:return value
    def picture(rel,stamp):
        for old,fp in lineage(rel,stamp):
            key=hashlib.sha256(f"{base/old}|{fp}|preview-v2|640".encode()).hexdigest()
            thumb=images.BASE/'thumbnails'/(key+'.jpg')
            if thumb.exists():
                with Image.open(thumb) as im:return im.convert('RGB').copy()
        with open_image(base/rel) as im:return ImageOps.exif_transpose(im).convert('RGB').copy()
    rows=[];missing=[]
    for group_index,group in enumerate(record['groups']):
        for rel in group['paths']:
            path=images.resolve(base,rel,file=True);fp=images.fingerprint(path)
            if fp!=group['fingerprints'][rel]:missing.append([rel,'changed']);continue
            value=cached(rel,fp,dino)
            if value is None:missing.append([rel,'no_cached_dino']);continue
            im=picture(rel,fp);im.thumbnail((240,240))
            rgb=np.asarray(im.resize((96,96)),dtype=np.float64)/255
            hsv=np.asarray(im.convert('HSV').resize((96,96)),dtype=np.int32)
            bins=(hsv[:,:,0]//16)*16+(hsv[:,:,1]//64)*4+hsv[:,:,2]//64
            hist=np.bincount(bins.ravel(),minlength=256).astype(float);hist/=hist.sum()
            gray=np.asarray(im.convert('L').resize((64,64)),dtype=float)/255
            gy,gx=np.gradient(gray);mag=np.hypot(gx,gy);angle=(np.arctan2(gy,gx)+np.pi)/(2*np.pi)
            edges=np.bincount(np.minimum((angle*12).astype(int),11).ravel(),weights=mag.ravel(),minlength=12)
            layout=np.asarray(im.resize((6,6)),dtype=float).reshape(-1)/255
            rows.append(dict(path=rel,group=group_index,manual=group.get('method')=='manual',dino=value,clip=cached(rel,fp,clip) if clip else None,hist=np.sqrt(hist),edges=edges,layout=layout,aspect=im.width/im.height,picture=im,meta=stored.get(rel,{})))
    n=len(rows);a,b=np.triu_indices(n,1);labels=np.array([r['group'] for r in rows]);same=labels[a]==labels[b]
    ds=cosine_rows([r['dino'] for r in rows])@cosine_rows([r['dino'] for r in rows]).T
    hs=cosine_rows([r['hist'] for r in rows])@cosine_rows([r['hist'] for r in rows]).T
    es=cosine_rows([r['edges'] for r in rows])@cosine_rows([r['edges'] for r in rows]).T
    layout=np.array([r['layout'] for r in rows]);ls=np.exp(-4*np.mean(np.abs(layout[:,None]-layout[None,:]),axis=2))
    ratios=np.log(np.array([r['aspect'] for r in rows]));aspect=np.exp(-np.abs(ratios[:,None]-ratios[None,:]))
    matrices=[ds,hs,es,ls,aspect];names=['dino_cls','colour_hist','edge_direction','spatial_colour','aspect_ratio']
    clip_ok=np.array([r['clip'] is not None for r in rows]);cs=None
    if clip_ok.all():
        cv=cosine_rows([r['clip'] for r in rows]);cs=cv@cv.T;matrices.insert(1,cs);names.insert(1,'clip_image')
    features=np.column_stack([matrix[a,b] for matrix in matrices])
    def distribution(values):return {str(p):round(float(np.percentile(values,p)),4) for p in [0,10,25,50,75,90,100]}
    best,threshold=best_threshold(same,ds[a,b])
    group_stats=[]
    for g in range(len(record['groups'])):
        ix=np.where(labels==g)[0];within=ds[np.ix_(ix,ix)];ga,gb=np.triu_indices(len(ix),1)
        group_stats.append(dict(group=g+1,size=len(ix),method=record['groups'][g].get('method'),state=record['groups'][g]['state'],dino=distribution(within[ga,gb]) if len(ix)>1 else None))
    # Distinct user-defined groups are a provisional negative signal, not hard cannot-link labels.
    folds=[];rng=np.random.default_rng(42);groups=np.unique(labels);rng.shuffle(groups)
    weights=[]
    for held_out in np.array_split(groups,5):
        held=np.isin(labels,held_out);train=~held[a]&~held[b];test=held[a]&held[b]
        if not same[train].any() or not same[test].any():continue
        baseline,cut=best_threshold(same[train],ds[a,b][train])
        fitted=fit_pair_model(features[train],same[train]);train_scores=predict(fitted,features[train]);_,model_cut=best_threshold(same[train],train_scores)
        folds.append(dict(held_groups=(held_out+1).tolist(),test_images=int(held.sum()),pairs=int(test.sum()),dino_threshold=round(cut,4),dino=prf(same[test],ds[a,b][test]>=cut),multi_feature=prf(same[test],predict(fitted,features[test])>=model_cut)))
        weights.append(fitted[2][1:])
    manual=np.array([r['manual'] for r in rows]);strict=manual[a]&manual[b]
    positives=np.where(same)[0];negatives=np.where(~same)[0]
    low=positives[np.argsort(ds[a,b][positives])[:12]];high=negatives[np.argsort(-ds[a,b][negatives])[:12]]
    report=dict(snapshot_id=record['id'],groups=len(record['groups']),photos=n,missing=missing,manual_photos=int(manual.sum()),positive_pairs=int(same.sum()),negative_pairs=int((~same).sum()),features=names,clip_coverage=int(clip_ok.sum()),dino_positive=distribution(ds[a,b][same]),dino_negative=distribution(ds[a,b][~same]),threshold_replay={str(t):prf(same,ds[a,b]>=t) for t in [.5,.6,.7,.75,.8,.85,.9]},best_in_sample=dict(threshold=round(threshold,4),**best),manual_only={str(t):prf(same[strict],ds[a,b][strict]>=t) for t in [.5,.7,.8]},group_stats=group_stats,group_disjoint_folds=folds,average_feature_weights={name:round(float(value),4) for name,value in zip(names,np.mean(weights,axis=0))},hard_positive_pairs=[dict(a=rows[a[k]]['path'],b=rows[b[k]]['path'],groups=[int(labels[a[k]])+1,int(labels[b[k]])+1],score=round(float(ds[a[k],b[k]]),4)) for k in low],hard_negative_pairs=[dict(a=rows[a[k]]['path'],b=rows[b[k]]['path'],groups=[int(labels[a[k]])+1,int(labels[b[k]])+1],score=round(float(ds[a[k],b[k]]),4)) for k in high])
    (OUT/'metrics.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    np.savez_compressed(OUT/'features.npz',features=features,a=a,b=b,groups=labels,dino=ds)
    font=ImageFont.truetype('C:/Windows/Fonts/arial.ttf',18)
    for page in range((len(record['groups'])+7)//8):
        sheet=Image.new('RGB',(1240,8*175),'white');draw=ImageDraw.Draw(sheet)
        for slot,g in enumerate(range(page*8,min((page+1)*8,len(record['groups'])))):
            subset=[r for r in rows if r['group']==g];draw.text((8,slot*175+8),f"G{g+1:02} n={len(subset)}",font=font,fill='black')
            if not subset:continue
            for column,ix in enumerate(np.unique(np.linspace(0,len(subset)-1,min(6,len(subset))).astype(int))):
                im=subset[ix]['picture'].copy();im.thumbnail((175,145));x=135+column*180+(175-im.width)//2;y=slot*175+24
                sheet.paste(im,(x,y))
        sheet.save(OUT/f'groups-{page+1}.jpg',quality=90)
    for title,indices in [('same_group_low_score',low[:8]),('different_groups_high_score',high[:8])]:
        sheet=Image.new('RGB',(1000,8*160),'white');draw=ImageDraw.Draw(sheet)
        for row,k in enumerate(indices):
            draw.text((6,row*160+6),f"{ds[a[k],b[k]]:.3f}  G{labels[a[k]]+1}/G{labels[b[k]]+1}",font=font,fill='black')
            for column,index in enumerate([a[k],b[k]]):
                im=rows[index]['picture'].copy();im.thumbnail((350,145));sheet.paste(im,(200+column*390,row*160+5))
        sheet.save(OUT/(title+'.jpg'),quality=90)
    compact={k:v for k,v in report.items() if k not in ['group_stats','hard_positive_pairs','hard_negative_pairs','missing']}
    print(json.dumps(compact,ensure_ascii=False,indent=2))
    print('OUTPUT',OUT)


if __name__=='__main__':main()
