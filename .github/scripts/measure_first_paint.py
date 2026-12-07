#!/usr/bin/env python3
"""Measure how the home-page signs behave from first paint to settled.

Opens the built site from a local preview in Chromium and WebKit, each run
in a new browser context (cold cache), with a slowed network (and, in
Chromium, a slowed CPU), at a few window widths. For each run it records:

  - layout-shift entries (Chromium only; WebKit has no layout-shift API),
  - first paint / first contentful paint,
  - the boxes (getBoundingClientRect) of the sign, board, map and Hockey
    sign in every animation frame from the start to settled,
  - when each sign font finished loading (document.fonts),
  - when body got has-masthead (and mc-ready, after the patch) and every
    value of data-md-color-scheme,
  - a short filmstrip of screenshots.

It prints one table and exits with 1 if, in any run, the sign moves or
resizes after it is first shown by more than --limit px, shows a night
frame on a day load, or hides again after it was shown. Exit 2 means the
test could not run (no browser, no server).

Run (from the repo root, with the site served on 127.0.0.1:8000):
    python .github/scripts/measure_first_paint.py --url http://127.0.0.1:8000/
Options: --browsers chromium,webkit  --widths 390,1024,1600  --runs 3
         --palette both|day|night  --limit 1.0  --out /tmp/fp
         --self-test (checks the analysis only; needs no browser)

Limits: headless WebKit does not draw CSS perspective, so its screenshots
show the sign flat; check the 3D look in real Safari. WebKit has no CPU
slowdown and no layout-shift entries here, and its network delay is added
per whole response (no streaming).
"""

import argparse
import asyncio
import base64
import json
import os
import sys
import time
from urllib.parse import urlparse

SIGN_FONTS = {
    "EBG800": ("EB Garamond", "450 900"),
    "EBG400": ("EB Garamond", "100 449"),
    "Archivo": ("Archivo Sign", "800"),
}

# Runs in the page before any page script (add_init_script).
INSTRUMENT_JS = r"""
(() => {
  if (window.__fp) return;
  const T = () => Math.round(performance.now());
  const fp = window.__fp = { samples: [], marks: [], shifts: [], fonts: {}, paint: {},
                             nightShown: 0, frames: 0, settled: false, timeOrigin: performance.timeOrigin };
  const mark = (what, value) => fp.marks.push({ t: T(), what, value: value === undefined ? null : value });
  try {
    new PerformanceObserver((l) => { for (const e of l.getEntries()) fp.shifts.push({ t: Math.round(e.startTime), value: e.value, input: e.hadRecentInput }); })
      .observe({ type: "layout-shift", buffered: true });
    fp.layoutShift = true;
  } catch (e) { fp.layoutShift = false; }
  try {
    new PerformanceObserver((l) => { for (const e of l.getEntries()) fp.paint[e.name] = Math.round(e.startTime); })
      .observe({ type: "paint", buffered: true });
  } catch (e) {}
  let scheme, classes = "";
  const body = () => {
    const b = document.body; if (!b) return;
    const s = b.getAttribute("data-md-color-scheme");
    if (s !== scheme) { mark("scheme", s); scheme = s; }
    const c = " " + b.className + " ";
    for (const k of ["has-masthead", "mc-ready"]) {
      const was = classes.indexOf(" " + k + " ") >= 0, now = c.indexOf(" " + k + " ") >= 0;
      if (now !== was) mark(now ? k : k + " removed");
    }
    classes = c;
  };
  new MutationObserver(body).observe(document, { subtree: true, childList: true, attributes: true, attributeFilter: ["class", "data-md-color-scheme"] });
  const Q = (s) => document.querySelector(s);
  const box = (el) => { if (!el) return null; const r = el.getBoundingClientRect(); return [r.left, r.top, r.width, r.height].map((v) => Math.round(v * 10) / 10); };
  const shown = () => {
    const sc = Q(".mc-scene"), sign = Q(".mc-sign");
    if (!sc || !sign) return false;
    const cs = getComputedStyle(sc);
    if (cs.display === "none" || cs.visibility === "hidden") return false;
    const r = sign.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const fonts = () => {
    if (!document.fonts) return;
    document.fonts.forEach((f) => {
      const k = f.family.replace(/["']/g, "") + "|" + f.weight + "|" + f.style;
      const o = fp.fonts[k] || (fp.fonts[k] = {});
      if (f.status === "loading" && o.loading == null) o.loading = T();
      if (f.status === "loaded" && o.loaded == null) o.loaded = T();
      if (f.status === "error" && o.error == null) o.error = T();
    });
  };
  let last = "";
  const frame = () => {
    fp.frames++;
    body(); fonts();
    const s = { shown: shown(), scheme: document.body ? document.body.getAttribute("data-md-color-scheme") : null,
                sign: box(Q(".mc-sign--rp") || Q(".mc-sign")), board: box(Q(".mc-sign__board")),
                map: box(Q(".mc-sign__map")), stick: box(Q(".mc-stick")) };
    if (s.shown && s.scheme === "slate") fp.nightShown++;
    const key = JSON.stringify(s);
    if (key !== last) { s.t = T(); fp.samples.push(s); last = key; }
    if (!fp.settled) requestAnimationFrame(frame);
  };
  requestAnimationFrame(frame);
  document.addEventListener("DOMContentLoaded", () => mark("DOMContentLoaded"));
  addEventListener("load", () => {
    mark("load");
    const ready = document.fonts ? document.fonts.ready : Promise.resolve();
    ready.then(() => { mark("fonts.ready"); setTimeout(() => { fonts(); fp.settled = true; mark("settled"); }, __SETTLE_MS__); });
  });
})();
"""

NIGHT_JS = r"""
try { localStorage.setItem(__KEY__, JSON.stringify({ index: 1, color: { media: "none", scheme: "slate", primary: "indigo", accent: "indigo" } })); } catch (e) {}
"""


def pick_font(fonts, family, weight):
    for k, v in fonts.items():
        fam, w, style = (k.split("|") + ["", "", ""])[:3]
        if fam == family and w == weight and style == "normal":
            return v
    return {}


def analyse(fp, limit):
    """Turn the page record into one result row. Pure function (self-tested)."""
    samples = sorted(fp.get("samples", []), key=lambda s: s["t"])
    marks = fp.get("marks", [])
    res = {"fp": fp.get("paint", {}).get("first-paint"), "fcp": fp.get("paint", {}).get("first-contentful-paint")}
    res["masthead"] = next((m["t"] for m in marks if m["what"] == "has-masthead"), None)
    res["ready"] = next((m["t"] for m in marks if m["what"] == "mc-ready"), None)
    res["schemes"] = [(m["t"], m["value"]) for m in marks if m["what"] == "scheme"]
    first = next((s for s in samples if s["shown"] and s.get("sign")), None)
    res["shown"] = first["t"] if first else None
    move = resize = 0.0
    blinks = 0
    moves = []
    if first:
        seen = False
        for s in samples:
            if s["t"] < first["t"]:
                continue
            if s["shown"]:
                seen = True
                for part in ("sign", "board", "map", "stick"):
                    a, b = first.get(part), s.get(part)
                    if not a or not b:
                        continue
                    dm = max(abs(a[0] - b[0]), abs(a[1] - b[1]))
                    dr = max(abs(a[2] - b[2]), abs(a[3] - b[3]))
                    if dm > limit or dr > limit:
                        moves.append((s["t"], part, round(dm, 1), round(dr, 1)))
                    move, resize = max(move, dm), max(resize, dr)
            elif seen:
                blinks += 1
                seen = False
    res["move"], res["resize"], res["blinks"], res["moves"] = round(move, 1), round(resize, 1), blinks, moves[:8]
    res["night"] = fp.get("nightShown", 0)
    shifts = [x for x in fp.get("shifts", []) if not x.get("input")]
    res["cls"] = round(sum(x["value"] for x in shifts), 4) if fp.get("layoutShift") else None
    fonts = fp.get("fonts", {})
    res["fonts"] = {}
    late = []
    for name, (fam, w) in SIGN_FONTS.items():
        f = pick_font(fonts, fam, w)
        t = f.get("loaded", f.get("error"))
        res["fonts"][name] = t if f else None
        if res["shown"] is not None and t is not None and t > res["shown"]:
            late.append(name)
    res["late_fonts"] = late
    fails = []
    if res["shown"] is None:
        fails.append("sign never shown")
    if res["move"] > limit:
        fails.append("moved %.1f px" % res["move"])
    if res["resize"] > limit:
        fails.append("resized %.1f px" % res["resize"])
    if res["night"]:
        fails.append("%d night frame(s)" % res["night"])
    if res["blinks"]:
        fails.append("hid again %d time(s)" % res["blinks"])
    res["fails"] = fails
    return res


def fmt(v):
    return "-" if v is None else str(v)


def table(rows, limit):
    head = ["browser", "width", "stored", "run", "FCP", "masthead", "shown", "EBG800", "Archivo",
            "schemes", "night", "blinks", "CLS", "move", "resize", "result"]
    lines = []
    for r in rows:
        x = r["res"]
        sch = " ".join("%s@%d" % (v, t) for t, v in x["schemes"]) or "-"
        result = "PASS" if not x["fails"] else "FAIL: " + "; ".join(x["fails"])
        if x["late_fonts"] and not x["fails"]:
            result += " (late: %s)" % ",".join(x["late_fonts"])
        elif x["late_fonts"]:
            result += "; late: %s" % ",".join(x["late_fonts"])
        lines.append([r["browser"], str(r["width"]), r["palette"], str(r["run"]), fmt(x["fcp"] or x["fp"]),
                      fmt(x["masthead"]), fmt(x["shown"]), fmt(x["fonts"]["EBG800"]), fmt(x["fonts"]["Archivo"]),
                      sch, str(x["night"]), str(x["blinks"]), fmt(x["cls"]), str(x["move"]), str(x["resize"]), result])
    widths = [max(len(head[i]), *(len(l[i]) for l in lines)) if lines else len(head[i]) for i in range(len(head))]
    out = [" | ".join(head[i].ljust(widths[i]) for i in range(len(head))),
           "-+-".join("-" * widths[i] for i in range(len(head)))]
    out += [" | ".join(l[i].ljust(widths[i]) for i in range(len(head))) for l in lines]
    out.append("Times in ms from navigation start. move/resize: largest change in px of the sign, board, map or")
    out.append("Hockey box after the sign is first shown (limit %.1f px). night: frames drawn in night with the sign" % limit)
    out.append("shown on a day load. late: sign fonts that finished loading after the sign was shown (a swap).")
    return "\n".join(out)


async def one_run(pw, args, browser_name, width, palette, run, out_dir):
    btype = getattr(pw, browser_name)
    height = {390: 844, 1024: 768}.get(width, 1000)
    browser = await btype.launch()
    try:
        ctx = await browser.new_context(viewport={"width": width, "height": height},
                                        device_scale_factor=2 if width <= 500 else 1)
        base = urlparse(args.url)
        await ctx.add_init_script(INSTRUMENT_JS.replace("__SETTLE_MS__", str(int(args.settle_ms))))
        if palette == "night":
            key = json.dumps(args.scope_path.rstrip("/") + "/.__palette")
            await ctx.add_init_script(NIGHT_JS.replace("__KEY__", key))
        latency = args.latency_ms / 1000.0
        bps = args.kbps * 1000 / 8.0

        async def route(r):
            host = urlparse(r.request.url).hostname
            if host != base.hostname:
                await r.abort()
                return
            if browser_name == "chromium":
                await r.continue_()
                return
            resp = await r.fetch()
            body = await resp.body()
            await asyncio.sleep(latency + len(body) / bps)
            await r.fulfill(response=resp, body=body)

        await ctx.route("**/*", route)
        page = await ctx.new_page()
        frames = []
        cdp = None
        if browser_name == "chromium":
            cdp = await ctx.new_cdp_session(page)
            await cdp.send("Network.enable")
            await cdp.send("Network.setCacheDisabled", {"cacheDisabled": True})
            await cdp.send("Network.emulateNetworkConditions", {
                "offline": False, "latency": args.latency_ms,
                "downloadThroughput": bps, "uploadThroughput": bps})
            await cdp.send("Emulation.setCPUThrottlingRate", {"rate": args.cpu})
            if args.film:
                def on_frame(ev):
                    frames.append((ev["metadata"].get("timestamp", 0) * 1000.0, ev["data"]))
                    asyncio.ensure_future(cdp.send("Page.screencastFrameAck", {"sessionId": ev["sessionId"]}))
                cdp.on("Page.screencastFrame", on_frame)
                await cdp.send("Page.startScreencast", {"format": "jpeg", "quality": 60, "everyNthFrame": 1})
        await page.goto(args.url, wait_until="commit", timeout=args.timeout_s * 1000)
        shots = []
        t_end = time.monotonic() + args.timeout_s
        while time.monotonic() < t_end:
            try:
                done = await page.evaluate("window.__fp && window.__fp.settled")
            except Exception:
                done = False
            if done:
                break
            if args.film and browser_name != "chromium" and len(shots) < args.frames:
                try:
                    t = await page.evaluate("Math.round(performance.now())")
                    shots.append((t, await page.screenshot(type="jpeg", quality=60, timeout=3000)))
                except Exception:
                    pass
            await asyncio.sleep(args.frame_ms / 1000.0)
        fp = await page.evaluate("window.__fp || null")
        if cdp is not None and args.film:
            try:
                await cdp.send("Page.stopScreencast")
            except Exception:
                pass
        if not fp:
            raise RuntimeError("page did not run the probe (is the URL right?)")
        if not fp.get("settled"):
            fp.setdefault("marks", []).append({"t": None, "what": "timeout", "value": None})
        if args.film:
            if frames:
                origin = fp.get("timeOrigin") or 0
                shots = [(round(ts - origin), base64.b64decode(data)) for ts, data in frames]
            save_film(shots, out_dir, "%s-%d-%s-%d" % (browser_name, width, palette, run), args.frames)
        return fp
    finally:
        await browser.close()


def save_film(shots, out_dir, name, keep):
    if not shots:
        return
    folder = os.path.join(out_dir, name)
    os.makedirs(folder, exist_ok=True)
    step = max(1, len(shots) // keep)
    for i, (t, data) in enumerate(shots[::step][:keep]):
        with open(os.path.join(folder, "%02d-%sms.jpg" % (i, t)), "wb") as fh:
            fh.write(data)


async def main_async(args):
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        print("Playwright is not installed: pip install playwright && python -m playwright install chromium webkit")
        return 2
    os.makedirs(args.out, exist_ok=True)
    palettes = ["day", "night"] if args.palette == "both" else [args.palette]
    rows = []
    async with async_playwright() as pw:
        for b in args.browsers.split(","):
            for w in [int(x) for x in args.widths.split(",")]:
                for pal in palettes:
                    for run in range(1, args.runs + 1):
                        try:
                            fp = await one_run(pw, args, b.strip(), w, pal, run, args.out)
                        except Exception as e:
                            print("could not run %s %d %s: %s" % (b, w, pal, str(e).splitlines()[0]))
                            return 2
                        res = analyse(fp, args.limit)
                        rows.append({"browser": b, "width": w, "palette": pal, "run": run, "res": res, "raw": fp})
    with open(os.path.join(args.out, "first-paint.json"), "w") as fh:
        json.dump(rows, fh, indent=1)
    print(table(rows, args.limit))
    for r in rows:
        for t, part, dm, dr in r["res"]["moves"]:
            print("  %s %d %s run %d: %s moved %.1f / resized %.1f px at %d ms" % (r["browser"], r["width"], r["palette"], r["run"], part, dm, dr, t))
    print("Raw data and filmstrips: %s" % os.path.abspath(args.out))
    return 1 if any(r["res"]["fails"] for r in rows) else 0


def self_test(limit):
    base = {"layoutShift": True, "paint": {"first-contentful-paint": 300}, "nightShown": 0,
            "marks": [{"t": 250, "what": "has-masthead", "value": None}, {"t": 10, "what": "scheme", "value": "default"}],
            "fonts": {"EB Garamond|450 900|normal": {"loaded": 280}, "Archivo Sign|800|normal": {"loaded": 290}},
            "shifts": []}
    still = dict(base, samples=[
        {"t": 300, "shown": True, "scheme": "default", "sign": [10, 20, 300, 200], "board": None, "map": None, "stick": None},
        {"t": 900, "shown": True, "scheme": "default", "sign": [10.4, 20, 300, 200], "board": None, "map": None, "stick": None}])
    jump = dict(base, samples=[
        {"t": 300, "shown": True, "scheme": "default", "sign": [10, 20, 300, 200], "board": None, "map": None, "stick": None},
        {"t": 700, "shown": True, "scheme": "default", "sign": [10, 34, 300, 186], "board": None, "map": None, "stick": None}])
    night = dict(still, nightShown=3)
    blink = dict(base, samples=[
        {"t": 300, "shown": True, "scheme": "default", "sign": [10, 20, 300, 200], "board": None, "map": None, "stick": None},
        {"t": 400, "shown": False, "scheme": "default", "sign": [10, 20, 300, 200], "board": None, "map": None, "stick": None},
        {"t": 500, "shown": True, "scheme": "default", "sign": [10, 20, 300, 200], "board": None, "map": None, "stick": None}])
    late = dict(still, fonts={"Archivo Sign|800|normal": {"loaded": 650}})
    checks = [("still", still, []), ("jump", jump, ["moved 14.0 px", "resized 14.0 px"]),
              ("night", night, ["3 night frame(s)"]), ("blink", blink, ["hid again 1 time(s)"]),
              ("never", dict(base, samples=[]), ["sign never shown"])]
    ok = True
    for name, fp, want in checks:
        got = analyse(fp, limit)["fails"]
        print("%-6s %s %s" % (name, "ok " if got == want else "BAD", got))
        ok = ok and got == want
    lf = analyse(late, limit)["late_fonts"]
    print("late   %s %s" % ("ok " if lf == ["Archivo"] else "BAD", lf))
    ok = ok and lf == ["Archivo"]
    rows = [{"browser": "chromium", "width": 390, "palette": "day", "run": 1, "res": analyse(still, limit)},
            {"browser": "webkit", "width": 1600, "palette": "night", "run": 1, "res": analyse(jump, limit)}]
    print(table(rows, limit))
    return 0 if ok else 1


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--url", default="http://127.0.0.1:8000/")
    ap.add_argument("--browsers", default="chromium,webkit")
    ap.add_argument("--widths", default="390,1024,1600")
    ap.add_argument("--palette", default="both", choices=["both", "day", "night"],
                    help="stored day/night choice before the visit: none (day) or night")
    ap.add_argument("--scope-path", default="/", help="site path the theme keys its storage on")
    ap.add_argument("--runs", type=int, default=1)
    ap.add_argument("--limit", type=float, default=1.0, help="largest allowed move or resize in CSS px")
    ap.add_argument("--latency-ms", type=float, default=150.0)
    ap.add_argument("--kbps", type=float, default=1600.0, help="download speed in kbit/s")
    ap.add_argument("--cpu", type=float, default=4.0, help="CPU slowdown (Chromium only)")
    ap.add_argument("--settle-ms", type=float, default=1500.0, help="wait after load and fonts.ready")
    ap.add_argument("--timeout-s", type=float, default=30.0)
    ap.add_argument("--no-film", dest="film", action="store_false")
    ap.add_argument("--frames", type=int, default=12, help="filmstrip pictures kept per run")
    ap.add_argument("--frame-ms", type=float, default=150.0)
    ap.add_argument("--out", default="first-paint-out")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        sys.exit(self_test(args.limit))
    sys.exit(asyncio.run(main_async(args)))


if __name__ == "__main__":
    main()
