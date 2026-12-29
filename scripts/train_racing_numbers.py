"""Entrena un detector de dorsales sin leer fotografías del inventario."""
import random
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont


def sample(positive, fonts, rng):
    bg = rng.randrange(256)
    image = Image.new('L', (100, 80), bg)
    draw = ImageDraw.Draw(image)
    for _ in range(rng.randrange(6)):
        draw.line([rng.randrange(100), 0, rng.randrange(100), 80],
                  rng.randrange(256), rng.randint(1, 16))
    panel = rng.choice([0, 255, bg])
    shape = rng.choice([draw.ellipse, draw.rectangle, None])
    if shape:
        shape((7, 3, 93, 77), fill=panel)
    else:
        panel = bg
    ink = 255 if panel < 128 else 0
    font = rng.choice(fonts)
    text = str(rng.randint(1, 99))
    if not positive:
        text = rng.choice(['', '', 'HP', 'GP', 'M', 'R', 'FI', 'O', 'b', 'X', 'TT',
                           'REPSOL', 'Red Bull', 'elf', 'DHL', 'P', 'KTM', 'RACING'])
    if text:
        box = font.getbbox(text)
        mask = Image.new('L', (box[2]-box[0]+8, box[3]-box[1]+8))
        ImageDraw.Draw(mask).text((4-box[0],4-box[1]), text, font=font, fill=255,
                                  stroke_width=rng.randrange(3))
        w = rng.randint(55, 85) if len(text)>1 else rng.randint(28, 51)
        h = rng.randint(45, 64)
        xy = ((100-w)//2+rng.randint(-6,6), (80-h)//2+rng.randint(-5,5))
        image.paste(ink, (*xy,xy[0]+w,xy[1]+h), mask.resize((w,h)))
    mat = cv2.getRotationMatrix2D((50,40),rng.uniform(-17,17),1)
    a = cv2.warpAffine(np.asarray(image),mat,(100,80),borderMode=cv2.BORDER_REPLICATE)
    return cv2.resize(a,(40,32),interpolation=cv2.INTER_AREA)


if __name__ == '__main__':
    rng = random.Random(4209)
    fonts = [ImageFont.truetype(str(Path('C:/Windows/Fonts')/(f+'.ttf')),64) for f in
             ('arialbd','arialbi','impact','ARIALNB','ARIALNBI','calibrib','bahnschrift')]
    import sys
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0,str(root/'app/services'))
    from racing_numbers import features
    y = np.array([1,-1,-1]*3500,np.float32)
    x = np.array([features(sample(k==1,fonts,rng)).flatten() for k in y])
    x = np.column_stack((x,np.ones(len(x))))
    weights = np.linalg.solve(x.T@x + 2*np.eye(x.shape[1]), x.T@y)
    np.savetxt(root/'app/services/racing_numbers.txt',weights,fmt='%.9g')
    print(np.percentile((x@weights)[y==1],[10,50,90]))
