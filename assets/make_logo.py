"""Génère logo.png pour le wiki XnTrader IVT (880×880, coins arrondis, fond sombre)."""
from PIL import Image, ImageDraw, ImageFont

W = H = 880
R = 120  # rayon coins

NAVY_TOP = (13, 23, 38)
NAVY_BOT = (27, 38, 59)
GREEN = (38, 191, 120)
RED = (229, 78, 81)
GOLD = (245, 184, 46)
WHITE = (240, 244, 248)
GRID = (44, 58, 82)

img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
d = ImageDraw.Draw(img)

# Fond dégradé vertical dans un masque arrondi
grad = Image.new("RGBA", (W, H))
gd = ImageDraw.Draw(grad)
for y in range(H):
    t = y / H
    c = tuple(int(a + (b - a) * t) for a, b in zip(NAVY_TOP, NAVY_BOT))
    gd.line([(0, y), (W, y)], fill=c + (255,))
mask = Image.new("L", (W, H), 0)
ImageDraw.Draw(mask).rounded_rectangle([0, 0, W - 1, H - 1], radius=R, fill=255)
img.paste(grad, (0, 0), mask)
d = ImageDraw.Draw(img)

# Grille discrète
for gy in range(180, 560, 90):
    d.line([(110, gy), (W - 110, gy)], fill=GRID + (90,), width=2)

# Chandeliers ascendants (corps, mèches) — un rouge pour le réalisme
# (x, bas_corps, haut_corps, bas_mèche, haut_mèche, couleur)
candles = [
    (170, 430, 360, 470, 335, GREEN),
    (285, 415, 345, 450, 320, GREEN),
    (400, 345, 400, 320, 430, RED),
    (515, 390, 290, 420, 262, GREEN),
    (630, 305, 215, 340, 188, GREEN),
]
cw = 58  # largeur corps
for x, b, t, wl, wh, col in candles:
    d.line([(x, wl), (x, wh)], fill=col + (255,), width=7)
    y0, y1 = min(t, b), max(t, b)
    d.rounded_rectangle([x - cw // 2, y0, x + cw // 2, y1], radius=10, fill=col + (255,))

# Flèche de tendance dorée passant au-dessus des chandeliers
pts = [(135, 470), (300, 395), (430, 430), (700, 205)]
d.line(pts, fill=GOLD + (255,), width=14, joint="curve")
# pointe de flèche
d.polygon([(700, 205), (640, 212), (676, 262)], fill=GOLD + (255,))
d.polygon([(700, 205), (700 - 60, 205 + 7), (700 - 24, 205 + 57)], fill=GOLD + (255,))

# Textes
f_big = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 118)
f_badge = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 64)

txt = "XnTrader"
tw = d.textlength(txt, font=f_big)
d.text(((W - tw) / 2, 555), txt, font=f_big, fill=WHITE + (255,))

# Badge IVT doré
bt = "IVT"
btw = d.textlength(bt, font=f_badge)
pad_x, pad_y = 46, 18
bx0 = (W - btw) / 2 - pad_x
bx1 = (W + btw) / 2 + pad_x
by0, by1 = 718, 718 + 64 + 2 * pad_y
d.rounded_rectangle([bx0, by0, bx1, by1], radius=24, fill=GOLD + (255,))
d.text(((W - btw) / 2, by0 + pad_y - 6), bt, font=f_badge, fill=NAVY_TOP + (255,))

img.save("/tmp/xntrader-ivt.wiki/logo.png")
print("logo.png écrit :", img.size)
