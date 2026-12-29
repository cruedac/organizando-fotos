"""Lecturas adicionales locales. No se asigna un piloto solo por su decoración."""
from collections import Counter
import re


class Readings(dict):
    def __init__(self):
        super().__init__()
        self.burst = None
        self.votes = Counter()
        self.colors = set()
        self.pairs = {}
        self.boxes = {}


def palette(image):
    import cv2
    import numpy as np
    # Excluir el cielo, la grada superior y la mayor parte del asfalto.
    w, h = image.size
    crop = image.crop((w//6, h//4, 5*w//6, 3*h//4))
    crop.thumbnail((360, 240))
    hsv = cv2.cvtColor(np.asarray(crop.convert('RGB')), cv2.COLOR_RGB2HSV)
    hue, sat, value = cv2.split(hsv)
    vivid = (sat >= 105) & (value >= 80)
    masks = {
        'rojo': (hue < 7) | (hue >= 171), 'naranja': (hue >= 7) & (hue < 21),
        'amarillo': (hue >= 21) & (hue <= 35), 'verde': (hue >= 37) & (hue < 78),
        'turquesa': (hue >= 78) & (hue < 97), 'azul': (hue >= 97) & (hue < 134),
        'rosa': (hue >= 145) & (hue < 171)}
    return {name for name, mask in masks.items() if (mask & vivid).mean() > .015}


def read_image(engine, image):
    import cv2
    import numpy as np
    texts = Readings()
    texts.colors = palette(image)
    w, h = image.size
    center = image.crop((w//4, h//4, 3*w//4, 3*h//4))

    def scan(array, bounds, angle=0, enhanced=False):
        height, width = array.shape[:2]
        x0,y0,x1,y1=bounds
        results, _ = engine(array, use_cls=not enhanced)
        numbers = set()
        for box, text, score in results or []:
            text = text.strip()
            if score < .80 or not text or len(text) > 64:
                continue
            if re.fullmatch(r'#?[1-9]\d{0,2}', text):
                if score < .90:
                    continue
                text = text.lstrip('#')
                numbers.add(int(text))
                if box is not None and score >= texts.get(text,0):
                    points = np.float32(box)
                    if enhanced:
                        mat = cv2.getRotationMatrix2D((width/2,height/2),-angle,1)
                        points = cv2.transform(points[None,:,:],mat)[0]
                    points /= (width,height)
                    if angle == 90:
                        points = np.column_stack((1-points[:,1],points[:,0]))
                    elif angle == 270:
                        points = np.column_stack((points[:,1],1-points[:,0]))
                    points = (points*(x1-x0,y1-y0)+(x0,y0))/(w,h)
                    texts.boxes[int(text)] = [*points.min(axis=0),*np.ptp(points,axis=0)]
            texts[text] = max(float(score), texts.get(text, 0))
        texts.votes.update(numbers)

    for angle in (None, 0, 90, 270):
        if angle and texts.votes:
            break
        region = image.copy() if angle is None else center.rotate(angle, expand=True)
        region.thumbnail((1440, 1440))
        bounds = (0,0,w,h) if angle is None else (w//4,h//4,3*w//4,3*h//4)
        scan(np.asarray(region.convert('RGB'))[:, :, ::-1].copy(),bounds,angle)

    # Ampliar el área de competición y realzar inscripciones de bajo contraste.
    if not texts.votes or not any(len(k) >= 4 for k in texts):
        grey = np.asarray(image.crop((w//6, h//5, 5*w//6, 4*h//5)).convert('L'))
        scale = min(2.5, 1540/max(grey.shape))
        grey = cv2.resize(grey, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
        grey = cv2.createCLAHE(clipLimit=2.3, tileGridSize=(12, 12)).apply(grey)
        grey = cv2.addWeighted(grey, 1.65, cv2.GaussianBlur(grey, (0, 0), 1.4), -.65, 0)
        height, width = grey.shape
        for angle in (0, -18, 18):
            matrix = cv2.getRotationMatrix2D((width/2, height/2), angle, 1)
            rotated = cv2.warpAffine(grey, matrix, (width, height), borderMode=cv2.BORDER_REPLICATE)
            scan(cv2.cvtColor(rotated, cv2.COLOR_GRAY2BGR),(w//6,h//5,5*w//6,4*h//5),angle,True)
            if texts.votes and max(texts.votes.values()) >= 2:
                break
    texts.colors.update(racing_colors(image))
    texts.pairs = read_pairs(engine, image, texts.boxes)
    return texts


def number_crops(image, locations=None):
    """Emparejar dos cifras de color y altura similares, incluso en un carenado inclinado."""
    import cv2
    import numpy as np
    small = image.copy()
    small.thumbnail((1800, 1500))
    arr = np.asarray(small.convert('RGB'))
    h, w = arr.shape[:2]
    hue, sat, val = cv2.split(cv2.cvtColor(arr, cv2.COLOR_RGB2HSV))
    masks = [(cv2.cvtColor(arr,cv2.COLOR_RGB2GRAY) < 70), (val > 190) & (sat < 75),
             (hue >= 78) & (hue < 105) & (sat > 60) & (val > 135),
             ((hue > 155) | (hue < 7)) & (sat > 105) & (val > 100),
             (hue >= 15) & (hue < 40) & (sat > 110) & (val > 150),
             (hue >= 105) & (hue < 138) & (sat > 90) & (val > 75)]
    proposals = []
    for color, mask in enumerate(masks):
        binary = mask.astype(np.uint8)*255
        if color == 0:
            dark = (cv2.cvtColor(arr, cv2.COLOR_RGB2GRAY)<42).astype(np.uint8)*255
        regions, _ = cv2.findContours(binary, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
        if color == 0:
            regions = list(regions)+list(cv2.findContours(dark,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)[0])
        chars = []
        for shape in regions:
            x,y,a,b = cv2.boundingRect(shape)
            if not (.1*w < x < .9*w and .13*h < y < .86*h and
                    max(10, .009*w) <= max(a,b) < .135*w and .24 <= a/b <= 3.2):
                continue
            area = cv2.contourArea(shape)
            if .26 < area/(a*b) < .94:
                chars.append((x+a/2, y+b/2, max(a,b), shape))
        for i,(x,y,size,shape) in enumerate(chars[:100]):
            for xx,yy,z,other in chars[:i]:
                if not .67 < size/z < 1.48:
                    continue
                dist = np.hypot(x-xx,y-yy)
                if not .35 < dist/max(size,z) < 1.18:
                    continue
                angle = np.degrees(np.arctan2(y-yy,x-xx)) % 180
                if angle > 115:
                    angle -= 180
                cx,cy = (x+xx)/2,(y+yy)/2
                factor = 64/max(size,z)
                mat = cv2.getRotationMatrix2D((cx,cy), angle, factor)
                mat[:,2] += [72-cx,48-cy]
                contours = [cv2.transform(s,mat) for s in (shape,other)]
                boxes = [cv2.boundingRect(s) for s in contours]
                if not all(31 <= b <= 85 and .19 < a/b < 1.35 for _,_,a,b in boxes):
                    continue
                score = size*(1 if color < 2 else 1.6)
                proposals.append((score,contours,binary,mat))
    for _,contours,binary,mat in sorted(proposals, key=lambda x:-x[0])[:16]:
        chip = np.full((96,144,3),255,np.uint8)
        cv2.drawContours(chip, contours, -1, (0,0,0), -1)
        mask = cv2.warpAffine(binary,mat,(144,96))
        chip[mask<128] = 255
        if locations is not None:
            corners = cv2.transform(np.float32([[[0,0],[144,0],[144,96],[0,96]]]),
                                    cv2.invertAffineTransform(mat))[0]/(w,h)
            locations.append([*corners.min(axis=0),*np.ptp(corners,axis=0)])
        yield chip


def read_pairs(engine, image, boxes=None):
    """Contrastar las cifras con cambios de grosor y perspectiva."""
    import cv2
    import numpy as np
    locations=[]
    chips = list(number_crops(image, locations)) if boxes is not None else list(number_crops(image))
    if not chips:
        return {}
    def digits(text):
        return bool(re.fullmatch('[1-9][0-9]', text))

    first, _ = engine.text_rec(chips)
    candidates = [(chip, text, score) for chip, (text, score) in zip(chips, first)
                  if digits(text) and score >= .55]
    readings = {}
    kernel = np.ones((3,3), np.uint8)
    for chip, text, score in candidates:
        variants = [cv2.erode(chip, kernel), cv2.dilate(chip, kernel)]
        for angle in (-10, 10):
            mat = cv2.getRotationMatrix2D((72,48), angle, 1)
            variants.append(cv2.warpAffine(chip,mat,(144,96),borderValue=(255,255,255)))
        if score < .84:
            x, y, w, h = cv2.boundingRect(255-cv2.cvtColor(chip, cv2.COLOR_BGR2GRAY))
            if w and h:
                variants.append(cv2.copyMakeBorder(chip[y:y+h, x:x+w], 12, 12, 12, 12,
                                                    cv2.BORDER_CONSTANT, value=(255,255,255)))
        extra, _ = engine.text_rec(variants)
        scores = [float(score)] + [float(s) for t,s in extra if t == text and s >= .60]
        if len(scores) >= 2 and max(scores) >= .84:
            if boxes is not None and int(text) not in boxes:
                boxes[int(text)] = locations[next(i for i,c in enumerate(chips) if c is chip)]
            readings[text] = max(readings.get(text,0), max(scores))
    return readings


def sponsor_clue(team, tokens, colors):
    # Decoraciones características. El dorsal y la clasificación siguen siendo obligatorios.
    links = (('renault', 'diac', 'amarillo'), ('renault', 'mildseven', 'azul'),
             ('renault', 'ing', 'amarillo'), ('ferrari', 'santander', 'rojo'),
             ('forceindia', 'kingfisher', 'naranja'), ('alpine', 'bwt', 'azul'),
             ('williams', 'komatsu', 'azul'), ('mclaren', 'chrome', 'naranja'),
             ('mercedes', 'petronas', 'turquesa'), ('leopard', 'anonimo', 'turquesa'))
    for fragment, sponsor, color in links:
        if team.startswith(fragment) and sponsor in tokens and color in colors:
            return f'{sponsor} y color {color}'


SPONSORS = ('Red Bull', 'Repsol', 'Petronas', 'Aramco', 'Castrol', 'Motul',
            'Lenovo', 'Mobil', 'Pirelli', 'Monster', 'Oracle', 'Vodafone',
            'Mild Seven', 'Kingfisher', 'Lucky Strike', 'DIAC', 'ING', 'Wegow',
            'Leopard', 'Gaviota', 'BWT', 'Komatsu', 'Avintia', 'Denssi', 'Stihl',
            'Santander', 'Ducati Corse', 'Liqui Moly', 'Movistar', 'Bankia')


def racing_colors(image):
    # Buscar pequeños paneles de color vivo rodeados de negro en el tercio central.
    import cv2
    import numpy as np
    w, h = image.size
    crop = image.crop((w//3, h//3, 2*w//3, 2*h//3)).resize((360, 240))
    hue, sat, value = cv2.split(cv2.cvtColor(np.asarray(crop), cv2.COLOR_RGB2HSV))
    green = (hue > 42) & (hue < 76) & (sat > 130) & (value > 120)
    nearby = cv2.dilate((value < 80).astype('uint8'), np.ones((13, 13), np.uint8))
    if .005 <= green.mean() <= .25 and (value < 80).mean() > .1 and nearby[green].mean() > .7:
        return {'verde y negro'}
    return set()
