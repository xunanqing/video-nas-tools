"""Ordered content rules, including optional bidirectional whole-to-region matching."""
from . import image_features as features

VERSION = 'six-stage-v5-recent'
RULE_ORDER = ('central', 'perimeter', 'offset', 'scale', 'text', 'full_frame')


def choose_recent(value, heads, centers, threshold, parameters, fallback, *, position, last_seen, **context):
    """Limit inactive anchors before any visual rule; never groups by proximity alone."""
    import numpy as np
    window=parameters.get('candidate_lookback',0)
    if not window or not len(heads):
        return choose(value,heads,centers,threshold,parameters,fallback,**context)
    if len(last_seen)!=len(heads):raise ValueError('候选组活动记录不一致')
    ages=position-np.asarray(last_seen)
    candidates=np.flatnonzero((ages>=0)&(ages<=window))
    if not len(candidates):
        return None,0.,{'rule':'new_group','rejected_by':'candidate_window','candidate_lookback':window,'candidate_count':0}
    local=dict(context)
    previous=context.get('previous')
    if previous is not None:
        positions=np.flatnonzero(candidates==previous['group_index'])
        local['previous']={**previous,'group_index':int(positions[0])} if len(positions) else None
    for name in ['head_text_loader','head_scale_loader']:
        loader=context.get(name)
        if loader is not None:local[name]=lambda i,read=loader:read(int(candidates[i]))
    colors=context.get('color_scores')
    if colors is not None and len(colors)==len(heads):local['color_scores']=np.asarray(colors)[candidates]
    index,score,evidence=choose(value,heads[candidates],centers[candidates],threshold,parameters,fallback,**local)
    evidence={**evidence,'candidate_lookback':window,'candidate_count':len(candidates)}
    if index is not None:
        index=int(candidates[index]);evidence['candidate_age']=int(ages[index])
    return index,score,evidence


def local_matrix(left, right, parameters, indices=None):
    import numpy as np
    regions = left.shape[-2]-1
    indices = list(range(regions)) if indices is None else indices
    overrides = parameters.get('block_thresholds') or [None]*regions
    cuts = np.array([parameters.get('block_threshold', .25) if overrides[i] is None else overrides[i] for i in indices])
    a, b = np.take(left, np.array(indices)+1, axis=-2), np.take(right, np.array(indices)+1, axis=-2)
    matrix = a @ np.swapaxes(b, -1, -2)
    return matrix, matrix >= np.maximum(cuts[:, None], cuts[None, :])


def best(scores, threshold):
    import numpy as np
    index = int(np.argmax(scores))
    return index if np.isfinite(scores[index]) and scores[index] + 1e-7 >= threshold else None


def choose(value, heads, centers, threshold, parameters, fallback, *, previous=None, text_loader=None, head_text_loader=None, color_scores=None, scale_loader=None, head_scale_loader=None):
    import numpy as np
    if not len(heads):
        return None, 1., {'rule': 'first'}
    p = parameters
    if p.get('color_guard',False):
        if color_scores is None or len(color_scores)!=len(heads):raise ValueError('缺少候选组的颜色复核结果')
        candidates=np.flatnonzero(np.asarray(color_scores)+1e-7>=p.get('color_similarity_min',.60))
        if not len(candidates):return None,0.,{'rule':'new_group','rejected_by':'color_guard'}
        previous_local=None
        if previous is not None and previous['group_index'] in candidates:
            previous_local={**previous,'group_index':int(np.flatnonzero(candidates==previous['group_index'])[0])}
        local_loader=(lambda i:head_text_loader(int(candidates[i]))) if head_text_loader is not None else None
        local_scale=(lambda i:head_scale_loader(int(candidates[i]))) if head_scale_loader is not None else None
        index,score,evidence=choose(value,heads[candidates],centers[candidates],threshold,{**p,'color_guard':False},fallback,
            previous=previous_local,text_loader=text_loader,head_text_loader=local_loader,scale_loader=scale_loader,head_scale_loader=local_scale)
        if index is not None:
            index=int(candidates[index]);evidence={**evidence,'color_similarity':float(color_scores[index]),'color_min':p.get('color_similarity_min',.60)}
        return index,score,evidence
    regional = value.ndim == 2
    if regional and p.get('center_priority'):
        ids = features.center_indices(value.shape[-2]-1)
        matrix, valid = local_matrix(value, heads, p, ids)
        diagonal = np.diagonal(matrix, axis1=-2, axis2=-1)
        hits = np.diagonal(valid, axis1=-2, axis2=-1) & (diagonal + 1e-7 >= p.get('center_block_threshold', .60))
        count = hits.sum(-1)
        score = np.where(hits, diagonal, 0).sum(-1)/np.maximum(count, 1)
        accepted = count >= p.get('center_min_matches', 3)
        index = best(np.where(accepted, score, -np.inf), 0.)
        if index is not None:
            return index, float(max(score[index], threshold)), {'rule': 'central', 'matched_blocks': int(count[index]), 'similarity': float(score[index]), 'block_floor': p.get('center_block_threshold', .60)}
    if regional and p.get('edge_priority'):
        ids = features.edge_indices(value.shape[-2]-1)
        matrix, valid = local_matrix(value, heads, p, ids)
        score = np.where(valid, matrix, -np.inf).max(axis=(-1,-2))
        index = best(score, p.get('edge_threshold', .90))
        if index is not None:
            a,b = np.unravel_index(np.argmax(np.where(valid[index], matrix[index], -np.inf)), matrix[index].shape)
            return index, float(max(score[index], threshold)), {'rule': 'perimeter', 'blocks': [ids[a]+1, ids[b]+1], 'similarity': float(score[index])}
    if regional and p.get('shift_priority') and previous is not None:
        matrix, valid = local_matrix(value, previous['vector'], p)
        score = float(np.where(valid, matrix, -np.inf).max())
        if score + 1e-7 >= p.get('shift_threshold', .90):
            a,b = np.unravel_index(np.argmax(np.where(valid, matrix, -np.inf)), matrix.shape)
            return previous['group_index'], max(score, threshold), {'rule': 'offset', 'previous': previous['path'], 'blocks': [int(a)+1,int(b)+1], 'similarity': score}
    if regional and p.get('scale_priority') and scale_loader is not None and head_scale_loader is not None:
        from .image_scale import BOXES
        global_scores=heads[:,0] @ value[0]
        eligible=np.flatnonzero(global_scores+1e-7>=p.get('scale_global_min',.50))
        if len(eligible):
            current=scale_loader()
            if current is None:
                eligible=[]
            accepted=[]
            for index in eligible:
                reference=head_scale_loader(int(index))
                if reference is None:
                    continue
                forward=reference @ value[0]
                backward=current @ heads[index,0]
                direction=0 if forward.max()>=backward.max() else 1
                matches=forward if direction==0 else backward
                region=int(matches.argmax());similarity=float(matches[region])
                gain=similarity-float(global_scores[index])
                if similarity+1e-7>=p.get('scale_threshold',.80) and gain+1e-7>=p.get('scale_min_gain',.10):
                    accepted.append((similarity,int(index),region,direction,gain))
            if accepted:
                similarity,index,region,direction,gain=max(accepted,key=lambda item:item[0])
                return index,max(similarity,threshold),{'rule':'scale','similarity':similarity,'global_similarity':float(global_scores[index]),
                    'gain':gain,'region':region+1,'box':list(BOXES[region]),'direction':'current_full_to_reference_region' if direction==0 else 'current_region_to_reference_full'}
    if p.get('text_priority') and text_loader is not None:
        global_scores = heads[:,0] @ value[0] if regional else heads @ value
        eligible = np.where(global_scores + 1e-7 >= p.get('text_global_threshold', .40))[0]
        if len(eligible):
            text = text_loader()
            for index in sorted(eligible, key=lambda i:-global_scores[i]):
                common = text & head_text_loader(int(index)) if text else set()
                if common:
                    return int(index), float(max(global_scores[index], threshold)), {'rule': 'text', 'text': sorted(common), 'global_similarity': float(global_scores[index])}
    plain = {**p, 'center_priority': False, 'edge_priority': False}
    index, score = fallback(value, heads, centers, threshold, plain)
    return index, score, {'rule': 'full_frame' if index is not None else 'new_group'}
