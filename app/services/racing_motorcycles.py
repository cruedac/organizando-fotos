"""Second pass for motorcycle numbers. Never infer a number from the team."""
from collections import defaultdict
from difflib import SequenceMatcher
import re

import cv2
import numpy as np

from app.services.racing_dorsal import search
from app.services.racing_numbers import detect


def team_words(tokens, rows, normalize):
    words = {normalize(w) for row in rows for w in row[-1][2].split()
             if len(normalize(w)) >= 6}
    words -= {'racing', 'factory', 'motogp', 'motorsport'}
    matches = {}
    for word in sorted(words - tokens):
        fragments = [(a, b) for a in tokens if len(a) >= 3 and word.startswith(a)
                     for b in tokens if len(b) >= 3 and word.endswith(b)
                     and len(word)-1 <= len(a)+len(b) <= len(word)]
        if fragments:
            matches[word] = '+'.join(sorted(fragments)[0])
    for token in sorted(tokens):
        if len(token) < 5 or not token.isalpha() or token in words:
            continue
        close = [w for w in words if abs(len(w)-len(token)) <= 1
                 and SequenceMatcher(None, token, w).ratio() >= .83]
        if len(close) == 1:
            matches.setdefault(close[0], token)
    return matches


def zones(image):
    """Separate clusters of sharp edges and saturated paint from the blurred track."""
    small = np.asarray(image.resize((640, 420)))
    hsv = cv2.cvtColor(small, cv2.COLOR_RGB2HSV)
    edges = cv2.cornerMinEigenVal(cv2.cvtColor(small, cv2.COLOR_RGB2GRAY), 3)
    mask = ((edges > .002) & (hsv[:, :, 1] > 45)).astype('uint8')
    blobs = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((13, 17), np.uint8))
    _, _, stats, _ = cv2.connectedComponentsWithStats(blobs)
    boxes = []
    for x, y, w, h, area in stats[1:]:
        if area < 75 or w < 14 or h < 10 or w > 5*h or h > 3*w or y+h < 60:
            continue
        score = area / (1 + ((x+w/2-320)/210)**2 + ((y+h/2-210)/130)**2)
        box = (max(0,x-w//2), max(0,y-h//2), min(640,x+w+w//2), min(420,y+h+h//2))
        boxes.append((score, tuple(round(v*s) for v,s in zip(box, (image.width/640,image.height/420)*2))))
    return [b for _, b in sorted(boxes, reverse=True)[:4]]


def fluorescent(engine, image, boxes):
    """Read separately the bright digits on each fairing, including oblique views."""
    patches, locations = [], []
    for (left, top, right, bottom), pale in [(box, mode) for box in boxes for mode in (False,True)]:
        crop = np.asarray(image.crop((left, top, right, bottom)))
        hsv = cv2.cvtColor(crop, cv2.COLOR_RGB2HSV)
        mask = cv2.inRange(hsv, (17, 75, 145), (48, 255, 255))
        if pale:
            mask = cv2.inRange(crop, (172,214,0), (255,255,255))
            mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((4,4),np.uint8))
        joined = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((2, 4), np.uint8))
        _, _, stats, _ = cv2.connectedComponentsWithStats(joined)
        for x,y,w,h,area in sorted(stats[1:], key=lambda a:-a[4])[:6]:
            if min(w,h)<12 or not .42<w/h<2.6 or not .22<area/(w*h)<.96:
                continue
            rect = [int(left+x),int(top+y),int(w),int(h)]
            if pale and np.mean(hsv[y:y+h,x:x+w,1] > 45)<.25:
                continue
            if rect in locations:
                continue
            locations.append(rect)
            chip = mask[y:y+h,x:x+w]
            for angle in (0,-25,25,-48,48):
                mat = cv2.getRotationMatrix2D((w/2,h/2),angle,80/max(w,h))
                mat[:,2] += [52-w/2,52-h/2]
                patch = cv2.warpAffine(chip,mat,(104,104))
                patches.append(cv2.cvtColor(255-patch,cv2.COLOR_GRAY2BGR))
    if not patches:
        return []
    reads,_ = engine.text_rec(patches)
    hits = []
    for i, rect in enumerate(locations):
        scores = defaultdict(list)
        for word,score in reads[5*i:5*i+5]:
            if re.fullmatch('[1-9][0-9]',word) and score >= .84:
                scores[word].append(float(score))
        if len(scores)==1:
            n, values = next(iter(scores.items()))
            if len(values)>=2 and max(values)>=.96:
                hits.append(dict(number=int(n), sector='color', score=max(values),
                                 votes=len(values), rect=rect))
    return hits


def enhance(engine, image, texts, rows, normalize):
    extra = search(engine, image)
    boxes = zones(image)
    hits = extra['observations'] + detect(engine, image) + fluorescent(engine, image, boxes)
    allowed = {r[-1][0] for r in rows}
    local = defaultdict(list)
    for hit in hits:
        if hit['number'] in allowed:
            local[hit['number']].append(hit)
    words = {normalize(t) for t in texts}
    # Keep evidence scoped to the vehicle when there are multiple numbers.
    texts.support = {}
    for n, observations in local.items():
        best = max(observations, key=lambda a:(a['votes'],a['score']))
        if n not in texts.votes and (best['votes'] >= 2 and best['score'] >= .94):
            texts.pairs[str(n)] = best['score']
        texts.support[n] = 'detector entrenado' if best.get('trained') else str(best['sector'])
    numbers = (set(texts.votes) | set(local) | {int(v) for v in texts.pairs}) & allowed
    texts.vehicle_words = {}
    if len(numbers) > 1:
        for box in boxes:
            x,y,x2,y2 = box
            inside = {n for n, obs in local.items() for o in obs
                      for a,b,w,h in [o['rect']] if x<a+w/2<x2 and y<b+h/2<y2}
            for n,(a,b,w,h) in texts.boxes.items():
                if n in allowed and x<(a+w/2)*image.width<x2 and y<(b+h/2)*image.height<y2:
                    inside.add(n)
            if len(inside) != 1:
                continue
            tile = image.crop(box)
            tile.thumbnail((960,960))
            reads,_ = engine(np.asarray(tile)[:,:,::-1].copy(),use_cls=False)
            tokens = {normalize(t) for _,t,s in reads or [] if s>=.86 and len(t)>=4}
            texts.vehicle_words.setdefault(inside.pop(),set()).update(tokens)
    if len(numbers) == 1:
        for t,score in extra['words'].items():
            if any(c.isalpha() for c in t):
                texts[t] = max(score,texts.get(t,0))
                words.add(normalize(t))
        texts.approx = team_words(words, rows, normalize)
    return texts
