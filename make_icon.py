import os
from collections import deque
from PIL import Image

d = os.path.dirname(os.path.abspath(__file__))
src = Image.open(os.path.join(d, "icon_raw.png")).convert("RGBA")
w, h = src.size
px = src.load()


def whiteish(x, y, t=30):
    r, g, b, a = px[x, y]
    return a > 0 and abs(r - 255) <= t and abs(g - 255) <= t and abs(b - 255) <= t


seen = [[False] * w for _ in range(h)]
q = deque()
for sx, sy in ((0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)):
    if whiteish(sx, sy):
        q.append((sx, sy))
        seen[sy][sx] = True
cleared = 0
while q:
    x, y = q.popleft()
    px[x, y] = (255, 255, 255, 0)
    cleared += 1
    for nx, ny in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
        if 0 <= nx < w and 0 <= ny < h and not seen[ny][nx] and whiteish(nx, ny):
            seen[ny][nx] = True
            q.append((nx, ny))

bbox = src.split()[3].getbbox()
pad = 2
box = (max(0, bbox[0] - pad), max(0, bbox[1] - pad),
       min(w, bbox[2] + pad), min(h, bbox[3] + pad))
badge = src.crop(box)
bw, bh = badge.size
side = max(bw, bh)
canvas = Image.new("RGBA", (side, side), (255, 255, 255, 0))
canvas.paste(badge, ((side - bw) // 2, (side - bh) // 2))

canvas.resize((256, 256), Image.LANCZOS).save(
    os.path.join(d, "app.ico"), format="ICO",
    sizes=[(s, s) for s in (16, 24, 32, 48, 64, 128, 256)])
canvas.save(os.path.join(d, "icon_preview.png"))

chk = canvas.load()
print("bbox", bbox, "canvas", canvas.size, "corner", chk[0, 0][3],
      "center", chk[side // 2, side // 2][3])
print("ico bytes", os.path.getsize(os.path.join(d, "app.ico")))