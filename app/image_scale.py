"""Cross-scale scene/content descriptors; no face or identity features."""
from . import image_features as features, image_tool as images, dinov2
from .image_codecs import open_image

BOXES = ((0,0,.5,.5),(.5,0,1,.5),(0,.5,.5,1),(.5,.5,1,1),
         (.25,.25,.75,.75),(.125,.125,.875,.875),(.25,0,.75,1),(.125,0,.875,1),
         (0,0,1,.5),(0,.25,1,.75),(0,.5,1,1))
VERSION = 'dino-scale-eleven-windows-v2'


def views(picture):
    from PIL import ImageOps
    rgb = ImageOps.exif_transpose(picture).convert('RGB')
    width,height=rgb.size
    if min(width,height)<8:
        raise ValueError('图片尺寸不足以进行近远景匹配')
    return [rgb.crop((int(x1*width),int(y1*height),int(x2*width),int(y2*height))) for x1,y1,x2,y2 in BOXES]


def descriptor(path, stamp, inference_batch=2):
    import numpy as np
    signature=VERSION+'|'+dinov2.version()
    with images.database() as db:
        row=db.execute('SELECT data FROM vectors WHERE path=? AND fingerprint=? AND signature=?',(str(path),stamp,signature)).fetchone()
        old=db.execute('SELECT data FROM vectors WHERE path=? AND fingerprint=? AND signature=?',(str(path),stamp,'dino-scale-eight-windows-v1|'+dinov2.version())).fetchone() if not row else None
    if row:
        value=np.frombuffer(row[0],dtype=np.float32)
        if value.size==len(BOXES)*384 and np.isfinite(value).all():
            return value.reshape(len(BOXES),384).copy()
    with open_image(path) as picture:
        crops=views(picture)
    prefix=np.frombuffer(old[0],dtype=np.float32) if old else np.array([])
    if prefix.size==8*384 and np.isfinite(prefix).all():
        value=np.concatenate([prefix.reshape(8,384),features.encode_views(crops[8:],inference_batch)])
    else:
        value=features.encode_views(crops,inference_batch)
    if images.fingerprint(path)!=stamp:
        raise ValueError('图片已变化，请重新分组')
    with images.database() as db:
        db.execute('INSERT OR REPLACE INTO vectors VALUES (?,?,?,?)',(str(path),stamp,signature,value.tobytes()))
    return value
