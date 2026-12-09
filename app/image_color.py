"""Small local color descriptors for corroborating semantic matches; source images read-only."""
from . import image_tool as images
from .image_codecs import open_image

SIGNATURE='color-hsv12x4x4-body25-75x15-85-v1'


def descriptor(path,stamp):
    import numpy as np
    from PIL import Image,ImageOps
    with images.database() as db:
        row=db.execute('SELECT data FROM vectors WHERE path=? AND fingerprint=? AND signature=?',(str(path),stamp,SIGNATURE)).fetchone()
    if row:
        value=np.frombuffer(row[0],dtype=np.float32)
        if value.size==384 and np.isfinite(value).all():return value.reshape(2,192).copy()
    with open_image(path) as image:
        rgb=ImageOps.exif_transpose(image).convert('RGB');w,h=rgb.size
        crops=[rgb,rgb.crop((w//4,h*15//100,w*3//4,h*85//100))];values=[]
        for crop in crops:
            hsv=np.asarray(crop.resize((128,128),Image.Resampling.BICUBIC).convert('HSV')).reshape(-1,3)
            hist=np.histogramdd(hsv,bins=(12,4,4),range=((0,256),(0,256),(0,256)))[0].ravel()
            values.append(np.sqrt(hist/hist.sum()))
    value=np.array(values,dtype=np.float32)
    if images.fingerprint(path)!=stamp:raise ValueError('颜色分析期间图片已变化')
    with images.database() as db:
        db.execute('INSERT OR REPLACE INTO vectors VALUES (?,?,?,?)',(str(path),stamp,SIGNATURE,value.tobytes()))
    return value
