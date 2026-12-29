"""Detector lineal multiescala con histogramas de gradientes orientados."""
from pathlib import Path
import re

import cv2
import numpy as np


def features(gray):
    h,w = gray.shape
    gray = gray[:h//8*8,:w//8*8]
    dx = cv2.Sobel(gray,cv2.CV_32F,1,0)
    dy = cv2.Sobel(gray,cv2.CV_32F,0,1)
    mag, angle = cv2.cartToPolar(dx,dy,angleInDegrees=True)
    bins = np.rint(angle/20).astype(np.uint8)%9
    hist = np.stack([cv2.resize(mag*(bins==i),(w//8,h//8),
                     interpolation=cv2.INTER_AREA) for i in range(9)],axis=2)
    return hist/np.sqrt(100+np.sum(hist**2,axis=2,keepdims=True))


def locate(gray, weights=None):
    if weights is None:
        weights = np.loadtxt(Path(__file__).with_suffix('.txt'),dtype=np.float32)
    kernel = weights[:-1].reshape(4,5,9)
    h,w = gray.shape
    boxes = []
    for side in (1440,1080,810,608,456,342,256):
        scale = side/max(h,w)
        if scale*min(h,w)<48:
            continue
        feat = features(cv2.resize(gray,None,fx=scale,fy=scale,interpolation=cv2.INTER_AREA))
        scores = sum(cv2.matchTemplate(feat[:,:,i],kernel[:,:,i],cv2.TM_CCORR)
                     for i in range(9)) + weights[-1]
        peaks = (scores==cv2.dilate(scores,np.ones((3,3),np.uint8))) & (scores>.35)
        for y,x in zip(*np.where(peaks)):
            priority = float(scores[y,x]) - .7*((x+2.5)*8/(w*scale)-.5)**2 - 1.4*((y+2)*8/(h*scale)-.5)**2
            boxes.append((priority, [round(int(v)/scale) for v in (x*8,y*8,40,32)]))
    selected = []
    for score,rect in sorted(boxes,reverse=True):
        x,y,a,b = rect
        if any(abs(x+a/2-i-c/2)<.3*max(a,c) and abs(y+b/2-j-d/2)<.3*max(b,d)
               for i,j,c,d in selected):
            continue
        selected.append(rect)
        if len(selected)==16:
            break
    return selected


def detect(engine,image):
    gray = cv2.cvtColor(np.asarray(image),cv2.COLOR_RGB2GRAY)
    from app.services.racing_training import active_weights
    base = locate(gray)
    weights = active_weights()
    observations = read_boxes(engine, gray, base)
    if weights is not None:
        learned = locate(gray, weights)
        observations.extend(read_trained(engine, gray, learned))
        candidates = [b for b in learned if b not in base]
        for hit in read_boxes(engine, gray, candidates):
            hit['trained'] = True
            observations.append(hit)
    return observations


def read_boxes(engine, gray, boxes):
    if not boxes:
        return []
    # Recuperar cifras cortadas en los bordes de la ventana deslizante.
    side = 192
    mosaic = np.full((side*4,side*4),128,np.uint8)
    tiles = []
    for i,(x,y,w,h) in enumerate(boxes):
        a,b = max(0,x-w//2),max(0,y-h//2)
        chip = gray[b:y+h+h//2,a:x+w+w//2]
        scale = (side-8)/max(chip.shape)
        tile = cv2.resize(chip,None,fx=scale,fy=scale,interpolation=cv2.INTER_CUBIC)
        u,v = i%4*side+4,i//4*side+4
        mosaic[v:v+tile.shape[0],u:u+tile.shape[1]] = tile
        tiles.append((a,b,u,v,scale,tile.shape))
    regions,_ = engine.text_det(cv2.cvtColor(mosaic,cv2.COLOR_GRAY2BGR))
    patches, rects = [], []
    for points in regions if regions is not None else []:
        x,y,w,h = cv2.boundingRect(np.float32(points))
        idx = y//side*4+x//side
        if idx>=len(tiles) or not .28<w/h<2.8 or h<12:
            continue
        a,b,u,v,scale,(th,tw) = tiles[idx]
        if x<u or y<v or x+w>u+tw or y+h>v+th:
            continue
        pts = (np.float32(points)-[u,v])/scale+[a,b]
        rx,ry,rw,rh = cv2.boundingRect(np.float32(pts))
        if any(abs(rx-i)<rw*.25 and abs(ry-j)<rh*.25 and abs(rw-k)<rw*.25
               for i,j,k,_ in rects):
            continue
        rects.append([rx,ry,rw,rh])
        width = round(64*w/h)
        dest = np.float32([[4,4],[width+4,4],[width+4,68],[4,68]])
        mat = cv2.getPerspectiveTransform(np.float32(pts),dest)
        patch = cv2.warpPerspective(gray,mat,(width+8,72))
        _,binary = cv2.threshold(patch,0,255,cv2.THRESH_BINARY+cv2.THRESH_OTSU)
        patches.extend(cv2.cvtColor(p,cv2.COLOR_GRAY2BGR) for p in (patch,binary))
    observations = []
    if patches:
        reads,_ = engine.text_rec(patches)
        for rect,(a,s),(b,t) in zip(rects,reads[::2],reads[1::2]):
            number = a.strip().lstrip('#')
            if (re.fullmatch('[1-9][0-9]{0,2}',number) and number==b.strip().lstrip('#')
                    and min(s,t)>=.94 and max(s,t)>=.98):
                observations.append(dict(number=int(number),score=float(min(s,t)),
                    rect=rect,sector='detector',votes=2))
    return observations

def read_trained(engine, gray, boxes):
    """Read the learned windows even when generic text detection misses the font."""
    if not boxes:
        return []
    variants = []
    for x,y,w,h in boxes:
        chip = cv2.resize(gray[y:y+h,x:x+w],(100,80),interpolation=cv2.INTER_CUBIC)
        for angle in (0,-12,12):
            matrix = cv2.getRotationMatrix2D((50,40),angle,1)
            view = cv2.warpAffine(chip,matrix,(100,80),borderMode=cv2.BORDER_REPLICATE)
            _,binary = cv2.threshold(view,0,255,cv2.THRESH_BINARY+cv2.THRESH_OTSU)
            variants.extend(cv2.cvtColor(a,cv2.COLOR_GRAY2BGR) for a in (view,binary))
    reads,_ = engine.text_rec(variants)
    hits = []
    for i,rect in enumerate(boxes):
        votes = {}
        for j,(word,score) in enumerate(reads[6*i:6*i+6]):
            number = word.strip().lstrip('#')
            if re.fullmatch('[1-9][0-9]{0,2}',number) and score>=.92:
                votes.setdefault(number,[]).append((j,float(score)))
        if len(votes)!=1:
            continue
        number, evidence = next(iter(votes.items()))
        best = max(v for _,v in evidence)
        if (len(evidence)>=3 and best>=.98 and len({j%2 for j,_ in evidence})==2):
            hits.append(dict(number=int(number),score=best,rect=rect,
                             sector='detector',votes=len(evidence),trained=True))
    return hits
