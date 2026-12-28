"""The inside of the mouth for face.py, from a photo that shows the teeth.

A closed-mouth portrait says nothing about the teeth, and modelled teeth in one colour look
drawn next to a real face. A photo of someone smiling has real ones:
`teeth_sheet` lifts them, gaps and shadows included, onto a smooth sheet that follows the
upper dental arch and sits in the closed-mouth head where the teeth are.
"""

from __future__ import annotations

import numpy as np
from PIL import Image, ImageFilter
from scipy import ndimage

ACROSS, DOWN = 41, 17          # sheet vertices
TEXELS = (512, 224)
SPEECH_LIGHT, SIDE_SHADE = 0.97, 0.50
ABOVE, BELOW = 0.25, 0.6      # how far the sheet reaches past the teeth, in tooth-row heights


def depth_buffer(uv, depth, triangles, size):
    """Nearest depth per pixel; triangles and vertices in pixel coordinates."""
    width, height = size
    buffer = np.full((height, width), np.inf)
    corners, z = uv[triangles], depth[triangles]
    low = np.maximum(np.floor(corners.min(1)).astype(int), 0)
    high = np.minimum(np.ceil(corners.max(1)).astype(int) + 1, [width, height])
    for (a, b, c), (za, zb, zc), (x0, y0), (x1, y1) in zip(corners, z, low, high):
        if x1 <= x0 or y1 <= y0:
            continue
        area = (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
        if abs(area) < 1e-9:
            continue
        x, y = np.meshgrid(np.arange(x0, x1) + 0.5, np.arange(y0, y1) + 0.5)
        wb = ((x - a[0]) * (c[1] - a[1]) - (y - a[1]) * (c[0] - a[0])) / area
        wc = ((b[0] - a[0]) * (y - a[1]) - (b[1] - a[1]) * (x - a[0])) / area
        inside = (wb >= -1e-6) & (wc >= -1e-6) & (wb + wc <= 1 + 1e-6)
        value = np.where(inside, za + wb * (zb - za) + wc * (zc - za), np.inf)
        region = buffer[y0:y1, x0:x1]
        np.minimum(region, value, out=region)
    return buffer


def hidden_vertices(uv, depth, triangles, size, *, scale=3, tolerance=0.0008):
    """Which vertices something else covers in the photo (tolerance in metres)."""
    size = [s * scale for s in size]
    buffer = depth_buffer(uv * scale, depth, triangles, size)
    column, row = np.clip((uv * scale).astype(int), 0, np.array(size) - 1).T
    return depth > buffer[row, column] + tolerance


def lip_shade(triangles, lips, hidden, *, rounds=6, darkest=0.18):
    """1 on skin the photo shows; lip skin it hides gets darker the further it is folded in.

    That skin only appears once the mouth opens, where the lips shade it. Its photo colour is
    whatever covered it, so without this the mouth has a flat, cut-out edge.
    """
    level = np.where(hidden & lips, np.inf, 0.0)
    edges = np.concatenate([triangles[:, [0, 1]], triangles[:, [1, 2]], triangles[:, [2, 0]]])
    edges = np.concatenate([edges, edges[:, ::-1]])
    for _ in range(rounds):
        nearest = level.copy()
        np.minimum.at(nearest, edges[:, 0], level[edges[:, 1]] + 1)
        level = nearest
    return np.maximum(darkest, 0.72 ** np.minimum(level, 50))


def arch_grid(template_teeth):
    """(DOWN, ACROSS, 3) smooth sheet just in front of the upper teeth, in template space."""
    x, y, z = template_teeth.T
    half = np.abs(x).max()
    bins = np.linspace(-half, half, 25)
    middle, front = [], []
    for a, b in zip(bins[:-1], bins[1:]):
        mine = (x >= a) & (x < b)
        if mine.any():
            middle.append((a + b) / 2)
            front.append(z[mine].max())
    curve = np.polynomial.Polynomial.fit(middle, front, 4)
    across = np.linspace(-half, half, ACROSS)
    height = np.ptp(y)
    down = np.linspace(y.max() + ABOVE * height, y.min() - BELOW * height, DOWN)
    grid = np.empty((DOWN, ACROSS, 3))
    grid[..., 0], grid[..., 1], grid[..., 2] = across, down[:, None], curve(across)
    return grid


def carry(template, fitted, points):
    """Template-space points moved the way a part of the head was (its best affine map)."""
    ones = lambda p: np.concatenate([p, np.ones((len(p), 1))], 1)
    matrix, *_ = np.linalg.lstsq(ones(template), fitted, rcond=None)
    return (ones(points.reshape(-1, 3)) @ matrix).reshape(points.shape)


def project(points, k):
    pixel = points @ np.asarray(k).T
    return pixel[..., :2] / pixel[..., 2:]


def bilinear(image, points):
    """image (H, W, C) at pixel coordinates (..., 2); pixel centres are at .5."""
    height, width = image.shape[:2]
    x = np.clip(points[..., 0] - 0.5, 0, width - 1.001)
    y = np.clip(points[..., 1] - 0.5, 0, height - 1.001)
    c, r = x.astype(int), y.astype(int)
    fx, fy = (x - c)[..., None], (y - r)[..., None]
    top = image[r, c] * (1 - fx) + image[r, c + 1] * fx
    return top * (1 - fy) + (image[r + 1, c] * (1 - fx) + image[r + 1, c + 1] * fx) * fy


def opening_mask(uv, depth, skin, inside, size, scale=3):
    """Pixels (photo size x scale) where the inside of the mouth is what the camera sees."""
    big = [s * scale for s in size]
    return depth_buffer(uv * scale, depth, inside, big) < depth_buffer(uv * scale, depth, skin, big)


def camera_space(face):
    matrix = face["W"].astype(np.float64)
    return face["base"] @ matrix[:3, :3].T + matrix[:3, 3]


def ramp(x, low, high):
    t = np.clip((x - low) / (high - low), 0, 1)
    return t * t * (3 - 2 * t)


def biting_edge(colour, end):
    """How much of each texel to keep so that the sheet ends where every single tooth does, 0..1.

    Below the teeth the smile shows gums, tongue and lower lip. Cut off in one line, with a rim of those left
    on, the row looks like a mouth guard. Enamel is told from them by being bright and hardly red; `end` is
    the texel row where the modelled teeth stop, and only the lower half of the teeth is looked at.
    """
    light = colour @ [0.3, 0.59, 0.11]
    tint = colour[..., 1] / np.maximum(colour[..., 0], 1)
    rows = np.arange(len(colour))[:, None]
    crown = slice(int(end * 0.45), int(end * 0.8))
    # Against the same tooth further up, not a fixed colour: on the shaded side enamel is as brown as gums in the light.
    own = lambda a: np.maximum(ndimage.gaussian_filter1d(np.percentile(a[crown], 75, axis=0), 8), 1e-3)
    enamel = ndimage.gaussian_filter(ramp(tint / own(tint), 0.80, 0.92) * ramp(light / own(light), 0.40, 0.65), 1.5)
    start = int(end * 0.6)
    # From the middle of the teeth down to the first texel that is no longer tooth; between two teeth that comes sooner.
    gone = np.minimum.accumulate(enamel[start:], axis=0) < 0.5
    last = np.minimum(start + np.where(gone.any(0), gone.argmax(0), len(gone)), end)
    # A notch between teeth is shallow and narrow; anything deeper is a dark gap, not the end of a tooth.
    last = np.maximum(last, ndimage.percentile_filter(last, 70, 61, mode="nearest") - 0.10 * end)
    # A spike narrower than a tooth is the tip of a lower tooth showing right under it.
    blunt = ndimage.grey_opening(last.astype(float), 19, mode="nearest")
    last = ndimage.gaussian_filter1d(np.where(last - blunt > 0.03 * end, blunt, last), 2.0)
    return 1 - ramp(rows, last - 5, last + 3)


def teeth_sheet(head, closed, smile, smile_photo, skin, inside, *, gain=1.0, inset=1.0):
    """The person's own upper teeth, ready to draw in the closed-mouth head.

    `closed` are that head's camera-space vertices, `smile` the fit of the other photo.
    Returns grid points (DOWN, ACROSS, 3) in the closed photo's camera space and an RGBA
    texture over the grid; it is transparent wherever the smile did not show the mouth.
    `inset` pulls the edge in from the lips by that many photo pixels. `gain` is one number: a gain
    per colour, to match the skin of the two photos, turned the teeth white or even blue.
    """
    teeth = head.group("teeth") & head.group("upper_teeth_and_gums")
    template = head.template[teeth]
    grid = arch_grid(template)
    open_vertices = camera_space(smile)
    size, scale = smile_photo.size, 3
    seen = opening_mask(smile["uv"], open_vertices[:, 2], skin, inside, size, scale)
    mask = Image.fromarray((seen * 255).astype(np.uint8))
    mask = mask.filter(ImageFilter.MinFilter(2 * round(inset * scale) + 1)).filter(ImageFilter.GaussianBlur(scale * 0.7))
    on_photo = project(carry(template, open_vertices[teeth], grid), smile["K"])
    width, height = TEXELS
    rows, columns = np.meshgrid(np.linspace(0, DOWN - 1, height), np.linspace(0, ACROSS - 1, width), indexing="ij")
    where = bilinear(on_photo, np.stack([columns + 0.5, rows + 0.5], -1))
    colour = bilinear(np.asarray(smile_photo.convert("RGB"), dtype=np.float64), where)
    alpha = bilinear(np.asarray(mask, dtype=np.float64)[..., None], where * scale)
    end = (1 + ABOVE) / (1 + ABOVE + BELOW) * (height - 1)
    alpha = alpha * biting_edge(colour, end)[..., None]
    # A smile bares the teeth to the light; in speech the lips and cheeks keep some of it off, most at the sides.
    side = np.abs(np.linspace(-1, 1, width))[None, :, None]
    # A few photo pixels per tooth, enlarged: bring back the lines between them, or the row reads as one piece.
    colour = np.maximum(colour + 0.7 * (colour - ndimage.gaussian_filter(colour, (7, 7, 0))), 0)
    colour = colour * gain * SPEECH_LIGHT * (1 - SIDE_SHADE * side ** 1.8)
    texture = np.concatenate([colour, alpha], -1).clip(0, 255).round().astype(np.uint8)
    return carry(template, closed[teeth], grid), Image.fromarray(texture, "RGBA")
