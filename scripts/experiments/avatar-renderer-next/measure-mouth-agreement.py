"""Score the new mouth against the original engine for every published character.

For each character the comparison page plays the same speech through both engines.
Three numbers come out per character, so problems show up without eyeballing:

* agreement: how closely the new mouth's opening follows the original's, as the
  correlation of their dark-interior area over time and the ratio of their means;
* added dark lines: thin dark lines on the lips and skin, outside the drawn
  opening, that the source frame does not have (cracks, corner seams), per
  thousand squared mouth widths;
* flicker: frame-to-frame change in the mouth area, new relative to original.

The page must already be published with the characters (publish-own-rig-preview.py
and publish-native-reference.py with --character). Outputs a JSON report, a
Markdown scorecard and a contact sheet of the worst added-dark frames.
"""

import argparse
import base64
import io
import json
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter
from playwright.sync_api import sync_playwright

ARGS = ["--no-sandbox", "--use-gl=angle", "--use-angle=gl-egl",
        "--ignore-gpu-blocklist", "--autoplay-policy=no-user-gesture-required"]

# Mouth box from the engine's crop region; both columns letterbox the same video.
SAMPLE = """() => {
  const {native, newer} = comparison, p = newer.player;
  // Hug this person's lips (corner to corner, upper lip to a little below the lower
  // one) so a beard or moustache does not count as an open mouth.
  const [l, t, r, b] = p.binding.region(p.videoFrame), s = (r - l) / 180;
  const rest = p.binding.restFrame(p.videoFrame), xs = rest.outer.map(q => q[0]), ys = rest.outer.map(q => q[1]);
  const mouth = Math.max(...xs) - Math.min(...xs);
  const box = [l + Math.min(...xs) * s, t + (Math.min(...ys) - mouth * .05) * s,
               mouth * s, (Math.max(...ys) - Math.min(...ys) + mouth * .3) * s];
  const grab = (canvas, scale) => {
    const o = document.createElement('canvas'); o.width = 64; o.height = 42;
    const g = o.getContext('2d');
    g.drawImage(canvas, box[0] * scale, box[1] * scale, box[2] * scale, box[3] * scale, 0, 0, 64, 42);
    const d = g.getImageData(0, 0, 64, 42).data, lum = new Array(64 * 42);
    for (let i = 0; i < lum.length; i++) lum[i] = .3 * d[i * 4] + .59 * d[i * 4 + 1] + .11 * d[i * 4 + 2];
    return lum;
  };
  return {frame: p.videoFrame, controls: Array.from(p.controls).slice(0, 6),
          original: grab(native.canvas, native.canvas.width / newer.canvas.width),
          renewed: grab(newer.canvas, 1)};
}"""

# Re-render one recorded frame both untouched and posed, and count pixels outside
# the drawn opening that became clearly darker than the source video.
ADDED_DARK = """async ([frame, controls]) => {
  const p = comparison.newer.player;
  await p.freeze(frame / 25 + 0.02);
  for (let k = 0; k < 100 && p.video.readyState < 2; k++) await new Promise(r => setTimeout(r, 20));
  const [l, t, r, b] = p.binding.region(p.videoFrame), w = r - l, h = b - t;
  const box = [Math.floor(l + w * .02), Math.floor(t + h * .15), Math.ceil(w * .96), Math.ceil(h * .7)];
  const read = () => p.canvas.getContext('2d').getImageData(...box).data;
  p.holdControls(new Float32Array(12)); p.draw(); const source = read();
  p.holdControls(Float32Array.from([...controls, 0, 0, 0, 0, 0, 0])); p.draw(); const posed = read();
  const g = p.lastGeometry, scale = w / 180;
  const mask = document.createElement('canvas'); mask.width = box[2]; mask.height = box[3];
  const m = mask.getContext('2d'); m.fillStyle = '#fff'; m.strokeStyle = '#fff'; m.lineWidth = Math.max(2, w / 60);
  m.beginPath();
  for (let i = 1; i <= 80; i++) {
    const x = l + g.cavity[i * 7] * scale - box[0], y = t + g.cavity[i * 7 + 1] * scale - box[1];
    i === 1 ? m.moveTo(x, y) : m.lineTo(x, y);
  }
  m.closePath(); m.fill(); m.stroke();
  const image = data => { const c = document.createElement('canvas'); c.width = box[2]; c.height = box[3];
    c.getContext('2d').putImageData(new ImageData(data, box[2], box[3]), 0, 0); return c.toDataURL(); };
  return {width: w, source: image(source), posed: image(posed), mask: mask.toDataURL()};
}"""


def decode(url):
    return Image.open(io.BytesIO(base64.b64decode(url.split(",")[1])))


def new_dark_lines(shot):
    """Thin dark lines on the lips and skin that the source frame does not have.

    A line is a pixel clearly darker than its surroundings. Lip motion moves whole
    areas, which stay close to their blurred surroundings, so it does not count;
    cracks and corner seams do."""
    def lines(image):
        gray = image.convert("L")
        local = np.asarray(gray.filter(ImageFilter.BoxBlur(3)), dtype=float)
        return np.asarray(gray, dtype=float) < local - 14
    source, posed = decode(shot["source"]), decode(shot["posed"])
    existing = Image.fromarray(lines(source).astype(np.uint8) * 255).filter(ImageFilter.MaxFilter(5))
    mask = decode(shot["mask"]).convert("L")
    opening = mask.filter(ImageFilter.MaxFilter(5))
    # Only the lips and the skin right around them: the jaw line moving is motion.
    reach = int(shot["width"] * 0.15) * 2 + 1
    near = np.asarray(mask.filter(ImageFilter.MaxFilter(reach))) > 0
    found = lines(posed) & (np.asarray(existing) == 0) & (np.asarray(opening) == 0) & near
    overlay = np.asarray(posed.convert("RGB")).copy()
    overlay[found] = [255, 0, 0]
    return float(found.sum() / shot["width"] ** 2 * 1000), Image.fromarray(overlay)


def dark_share(lum):
    lum = np.asarray(lum)
    skin = np.percentile(lum, 70)
    return float((lum < skin * .45).mean())


def agreement(original, renewed):
    """Best correlation within three samples of lag, and the ratio of means."""
    best = -1.0
    for lag in range(-3, 4):
        a = original[max(0, lag):len(original) + min(0, lag)]
        b = renewed[max(0, -lag):len(renewed) + min(0, -lag)]
        if len(a) > 5 and np.std(a) > 0 and np.std(b) > 0:
            best = max(best, float(np.corrcoef(a, b)[0, 1]))
    return best, float(np.mean(renewed) / max(np.mean(original), 1e-4))


def measure(page, url, samples):
    page.goto(url)
    page.wait_for_function("window.comparisonReady", timeout=90000)
    page.click("#play")
    page.wait_for_timeout(500)
    rows = []
    for _ in range(samples):
        rows.append(page.evaluate(SAMPLE))
        page.wait_for_timeout(25)
    original = np.array([dark_share(r["original"]) for r in rows])
    renewed = np.array([dark_share(r["renewed"]) for r in rows])
    correlation, ratio = agreement(original, renewed)
    flicker = lambda key: float(np.mean([np.abs(np.subtract(rows[i][key], rows[i - 1][key])).mean()
                                          for i in range(1, len(rows))]))
    flicker_ratio = flicker("renewed") / max(flicker("original"), 1e-6)
    page.click("#stop")
    # Re-render the most open recorded frames, where cracks and lines show most.
    speaking = sorted(rows, key=lambda r: -dark_share(r["renewed"]))[:8]
    dark = [new_dark_lines(page.evaluate(ADDED_DARK, [r["frame"], r["controls"]])) for r in speaking]
    worst = max(dark, key=lambda d: d[0])
    return {
        "agreementCorrelation": round(correlation, 3),
        "openingRatio": round(ratio, 3),
        "flickerRatio": round(flicker_ratio, 3),
        "addedDark": round(float(np.median([d[0] for d in dark])), 2),
        "addedDarkWorst": round(worst[0], 2),
        "worstImage": worst[1],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="https://127.0.0.1:8790/experiments/avatar-own-rig/compare.html")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--samples", type=int, default=100)
    parser.add_argument("--only", nargs="*", help="character ids; default all published plus the sample")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    results = {}
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path="/usr/bin/google-chrome", headless=True, args=ARGS)
        try:
            context = browser.new_context(ignore_https_errors=True, viewport={"width": 1400, "height": 1000})
            page = context.new_page()
            page.goto(args.url)
            listed = page.evaluate("fetch('./characters/index.json').then(r => r.ok ? r.json() : [])")
            context.close()
            for name in args.only or ["sample", *listed]:
                context = browser.new_context(ignore_https_errors=True, viewport={"width": 1400, "height": 1000})
                page = context.new_page()
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                try:
                    url = args.url + ("" if name == "sample" else f"?c={name}")
                    results[name] = measure(page, url, args.samples)
                except Exception as error:
                    results[name] = {"error": str(error)[:200]}
                if errors:
                    results[name]["pageErrors"] = errors[:3]
                print(name, {k: v for k, v in results[name].items() if k != "worstImage"}, flush=True)
                context.close()
        finally:
            browser.close()
    images = {name: r.pop("worstImage") for name, r in results.items() if "worstImage" in r}
    (args.out / "summary.json").write_text(json.dumps(results, indent=2, ensure_ascii=False))
    ranked = sorted((n for n in results if "error" not in results[n]),
                    key=lambda n: -results[n]["addedDarkWorst"])
    lines = ["| 人物 | 張嘴走勢相關 | 開口新/原 | 閃動新/原 | 多出暗線（中位／最差） |", "|---|---|---|---|---|"]
    for name in ranked:
        r = results[name]
        lines.append(f"| {name} | {r['agreementCorrelation']} | {r['openingRatio']} | {r['flickerRatio']} "
                     f"| {r['addedDark']} / {r['addedDarkWorst']} |")
    for name, r in results.items():
        if "error" in r:
            lines.append(f"| {name} | 失敗：{r['error']} | | | |")
    (args.out / "scorecard.md").write_text("\n".join(lines) + "\n")
    tiles = []
    for name in ranked[:8]:
        image = images[name].convert("RGB")
        image = image.resize((300, int(300 * image.height / image.width)))
        ImageDraw.Draw(image).text((4, 4), f"{name} {results[name]['addedDarkWorst']}", fill=(255, 0, 0))
        tiles.append(image)
    if tiles:
        sheet = Image.new("RGB", (300 * 4, max(t.height for t in tiles) * ((len(tiles) + 3) // 4)), "white")
        for k, tile in enumerate(tiles):
            sheet.paste(tile, ((k % 4) * 300, (k // 4) * tiles[0].height))
        sheet.save(args.out / "worst-added-dark.png")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
