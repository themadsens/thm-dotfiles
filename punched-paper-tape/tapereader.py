#!/usr/bin/env python3
"""
tapereader.py - read 7-level punched paper tape from a live camera (or a video
file) with on-screen pace feedback, and decode it to text.

Typical use on a Mac with an iPhone as Continuity Camera:

    python3 tapereader.py --list-cameras          # find the iPhone's number
    python3 tapereader.py --camera 1 --out mytape # read live

    python3 tapereader.py --video clip.mov --out mytape   # read a recording
    python3 tapereader.py decode mytape.jsonl             # re-decode later

Keys in the window:
    r  select the tape area again (drag a box over the lit tape, press Enter)
    c  calibrate (hold a well-punched stretch of tape still in the box first)
    space  pause / resume reading
    q  quit and save

Output:  <out>.jsonl  one line per tape column (raw hole readings)
         <out>.txt    best decoding as text
"""
import argparse
import json
import math
import os
import sys
import time

import warnings

import cv2
import numpy as np

warnings.filterwarnings("ignore", category=RuntimeWarning)

CAL_FILE = "tape_calibration.json"

# Pace limits in tape columns per video frame. Measured on a 30 fps iPhone
# feed: above ~0.75 columns/frame motion blur starts merging the holes.
PACE_GOOD = 0.45
PACE_MAX = 0.75


# --------------------------------------------------------------------------
# geometry helpers
# --------------------------------------------------------------------------

def crop(gray, roi):
    x, y, w, h = roi
    return gray[y:y + h, x:x + w]


def blobs(binary, min_area=6):
    n, _, st, cen = cv2.connectedComponentsWithStats(binary, connectivity=8)
    keep = st[1:, 4] >= min_area
    return st[1:][keep], cen[1:][keep]


def round_blobs(st, cen):
    """Keep only roughly round, hole-sized blobs (drops light leaks and edges)."""
    if len(cen) == 0:
        return st, cen
    w, h, a = st[:, 2].astype(float), st[:, 3].astype(float), st[:, 4].astype(float)
    ok = (a >= 12) & (w / h > 0.6) & (w / h < 1.8) & (a / (w * h) > 0.55)
    if ok.sum():
        med = np.median(h[ok])
        ok &= (h < 2.2 * med)
    return st[ok], cen[ok]


def line_frame(theta):
    """Unit vector along the tape (pointing +x) and the normal (pointing down)."""
    d = np.array([math.cos(theta), math.sin(theta)])
    nrm = np.array([-math.sin(theta), math.cos(theta)])
    return d, nrm


def fit_band_line(binary, theta, c, halfwidth):
    """Refit the sprocket line using all hole pixels within a band around it.
    Line: v = -sin(t) x + cos(t) y = c.  Returns (theta, c, npixels)."""
    ys, xs = np.nonzero(binary)
    if len(xs) < 20:
        return theta, c, 0
    v = -math.sin(theta) * xs + math.cos(theta) * ys
    m = np.abs(v - c) < halfwidth
    if m.sum() < 20:
        return theta, c, int(m.sum())
    pts = np.stack([xs[m], ys[m]], 1).astype(np.float32)
    if len(pts) > 3000:                      # plenty for a line, and keeps it fast
        pts = pts[np.linspace(0, len(pts) - 1, 3000).astype(int)]
    vx, vy, px, py = cv2.fitLine(pts, cv2.DIST_HUBER, 0, 0.01, 0.01).ravel()
    if vx < 0:
        vx, vy = -vx, -vy
    t = math.atan2(vy, vx)
    if abs(t - theta) > math.radians(4):   # implausible jump, keep old
        return theta, c, 0
    c2 = -math.sin(t) * px + math.cos(t) * py
    return t, c2, int(m.sum())


# --------------------------------------------------------------------------
# calibration
# --------------------------------------------------------------------------

def auto_calibrate(grays, roi):
    """Work out threshold, sprocket line, pitch and data-lane offsets from a
    few frames of a well-punched stretch of tape held (nearly) still."""
    rois = [crop(g, roi) for g in grays]
    allpix = np.concatenate([r.ravel() for r in rois])
    otsu, _ = cv2.threshold(allpix.reshape(1, -1), 0, 255,
                            cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    paper = float(np.median(allpix))
    hole = float(np.percentile(allpix, 99.5))
    thresh = max(otsu, paper + 0.45 * (hole - paper))

    best = None
    for r in rois:
        _, b = cv2.threshold(r, thresh, 255, cv2.THRESH_BINARY)
        st, cen = round_blobs(*blobs(b))
        if len(cen) < 10:
            continue
        xs, ys = cen[:, 0], cen[:, 1]
        # scan angles for the densest row of holes: that is the sprocket row
        top = None
        for deg in np.arange(-12, 12.01, 0.25):
            t = math.radians(deg)
            v = -math.sin(t) * xs + math.cos(t) * ys
            hist, edges = np.histogram(v, bins=np.arange(v.min() - 2, v.max() + 3, 2.0))
            i = int(np.argmax(hist))
            if top is None or hist[i] > top[0]:
                top = (hist[i], t, edges[i] + 1.0)
        if best is None or top[0] > best[0]:
            best = (top[0], top[1], top[2], r, b, st, cen)
    if best is None or best[0] < 8:
        raise RuntimeError("could not find a row of sprocket holes - is the lit tape inside the box?")

    _, theta, c, r, b, st, cen = best
    theta, c, _ = fit_band_line(b, theta, c, 4.0)
    d, nrm = line_frame(theta)
    v = cen @ nrm
    u = cen @ d
    insp = np.abs(v - c) < 4.0
    us = np.sort(u[insp])
    du = np.diff(us)
    p0 = float(np.median(du))
    du = du[(du > 0.7 * p0) & (du < 1.3 * p0)]
    pitch = float(np.median(du))
    theta, c, _ = fit_band_line(b, theta, c, 0.35 * pitch)
    d, nrm = line_frame(theta)

    # data lanes: offsets from the sprocket line, in units of pitch, from all frames
    rel = []
    for r2 in rois:
        _, b2 = cv2.threshold(r2, thresh, 255, cv2.THRESH_BINARY)
        t2, c2, n2 = fit_band_line(b2, theta, c, 0.35 * pitch)
        if n2 == 0:
            continue
        _, nrm2 = line_frame(t2)
        st2, cen2 = round_blobs(*blobs(b2))
        vv = (cen2 @ nrm2 - c2) / pitch
        rel.extend(vv[np.abs(vv) > 0.6])
    rel = np.array(rel)
    hist, edges = np.histogram(rel, bins=np.arange(-8, 8.01, 0.1))
    hist = np.convolve(hist, [1, 2, 3, 2, 1], mode="same")
    lanes = []
    order = np.argsort(hist)[::-1]
    for i in order:
        if hist[i] < 0.08 * hist[order[0]] or len(lanes) == 8:
            break
        cand = edges[i] + 0.05
        if all(abs(cand - l) > 0.6 for l in lanes):
            lanes.append(cand)
    # refine each lane to the mean of its members
    lanes = sorted(float(np.mean(rel[np.abs(rel - l) < 0.35])) for l in lanes)
    if len(lanes) < 5 or len(us) < 8:
        raise RuntimeError("found only %d data lanes - calibrate on a stretch with plenty of "
                           "holes in every channel" % len(lanes))
    regular = np.mean((np.diff(us) > 0.8 * pitch) & (np.diff(us) < 1.2 * pitch))
    if regular < 0.6:
        raise RuntimeError("the sprocket holes don't look evenly spaced - is the tape sharp and still?")

    # sprocket hole size, for the blur estimate, and the height that tells
    # sprocket holes from data holes
    spw = np.median(st[insp, 2]) if insp.any() else pitch * 0.5
    sph = float(np.median(st[insp, 3])) if insp.any() else 0.48 * pitch
    vrel = (cen @ nrm - c) / pitch
    dat = np.abs(vrel) > 0.6
    dah = float(np.median(st[dat, 3])) if dat.any() else 0.78 * pitch
    h_split = (sph + dah) / 2 if dah > sph + 1.5 else 0.63 * pitch
    cal = dict(roi=list(map(int, roi)), thresh=float(thresh), paper=paper, hole=hole,
               theta=float(theta), c=float(c), pitch=pitch, lanes=lanes,
               sprocket_w=float(spw), h_split=float(h_split))
    return cal


def calibrate_from_video(path, roi, rotate=False):
    """Try calibrating on short groups of frames through a video and keep the
    result that most groups agree on."""
    cap = cv2.VideoCapture(path)
    n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or 3000
    results = []
    for start in range(0, n, max(n // 25, 10)):
        cap.set(cv2.CAP_PROP_POS_FRAMES, start)
        gs = []
        for _ in range(4):
            ok, f = cap.read()
            if not ok:
                break
            if rotate:
                f = cv2.rotate(f, cv2.ROTATE_180)
            gs.append(cv2.cvtColor(f, cv2.COLOR_BGR2GRAY))
        if len(gs) < 4:
            continue
        try:
            results.append(auto_calibrate(gs, roi))
        except Exception:
            pass
    cap.release()
    if not results:
        raise SystemExit("Could not calibrate from the video. Check the --roi box.")
    counts = {}
    for r in results:
        counts[len(r["lanes"])] = counts.get(len(r["lanes"]), 0) + 1
    nl = max(counts, key=counts.get)
    good = [r for r in results if len(r["lanes"]) == nl]
    best = dict(good[len(good) // 2])
    best["lanes"] = [float(x) for x in np.median([r["lanes"] for r in good], axis=0)]
    best["pitch"] = float(np.median([r["pitch"] for r in good]))
    return best


def describe_cal(cal):
    lanes = cal["lanes"]
    above = sum(1 for l in lanes if l < 0)
    return ("pitch %.1f px, tilt %.1f deg, %d data lanes (%d on one side of the "
            "sprocket row, %d on the other), threshold %.0f"
            % (cal["pitch"], math.degrees(cal["theta"]), len(lanes), above,
               len(lanes) - above, cal["thresh"]))


# --------------------------------------------------------------------------
# the reader: tracks the tape and accumulates readings per column
# --------------------------------------------------------------------------

class Reader:
    def __init__(self, cal):
        self.cal = cal
        x, y, w, h = cal["roi"]
        self.w, self.h = w, h
        # motion is measured on a half-size copy with FFT-friendly dimensions
        self.pc_size = (cv2.getOptimalDFTSize(max(w // 2, 16)), cv2.getOptimalDFTSize(max(h // 2, 16)))
        self.pc_scale = (w / self.pc_size[0], h / self.pc_size[1])
        self.window = cv2.createHanningWindow(self.pc_size, cv2.CV_32F)
        # height that separates sprocket holes (small) from data holes
        self.h_split = cal.get("h_split", 0.63 * cal["pitch"])
        self.reset_tracking()
        self.cols = {}        # (segment, k) -> [sum_w, sum_wv (7), n]
        self.seg_motion = {}  # segment -> total movement (sign = direction)
        self.segment = 0
        self.lost_events = 0
        self.frames = 0

    def reset_tracking(self):
        self.prev = None
        self.theta = self.cal["theta"]
        self.c = self.cal["c"]
        self.anchor_u = None   # u-position (px along tape) of column anchor_k
        self.anchor_k = 0
        self.vel = 0.0         # px per frame along the tape
        self.pitch = self.cal["pitch"]
        self.status = {}

    def step(self, gray, sample=True):
        cal = self.cal
        r = crop(gray, cal["roi"])
        rf = cv2.resize(r, self.pc_size, interpolation=cv2.INTER_AREA).astype(np.float32)
        self.frames += 1
        st = {"lost": False}

        # 1. how far did the tape move since last frame?
        shift, resp = (0.0, 0.0), 0.0
        if self.prev is not None:
            sh, resp = cv2.phaseCorrelate(self.prev, rf, self.window)
            shift = (sh[0] * self.pc_scale[0], sh[1] * self.pc_scale[1])
        self.prev = rf

        # 2. find the sprocket row afresh in every frame. Sprocket holes are
        #    smaller (less tall) than data holes, which tells them apart from a
        #    row of data holes; a long streak of light (a leak past the tape
        #    edge) is far too wide to count. So the reader can't slide off onto
        #    the wrong row, and finds the right one again if the tape jumps.
        _, b = cv2.threshold(r, cal["thresh"], 255, cv2.THRESH_BINARY)
        c_pred = self.c + (-math.sin(self.theta) * shift[0] + math.cos(self.theta) * shift[1])
        stt, cen = blobs(b, min_area=4)
        p = self.pitch
        d, nrm = line_frame(self.theta)
        members = np.zeros(len(cen), bool)
        if len(cen):
            hh, ww = stt[:, 3], stt[:, 2]
            small = (hh <= self.h_split) & (hh >= 2) & (ww <= 1.6 * p)
            if small.sum() >= 5:
                v = cen @ nrm
                vs = v[small]
                best = None
                for cand in np.unique(np.round(vs / (0.25 * p))):
                    vc = cand * 0.25 * p
                    m = np.abs(vs - vc) < 0.3 * p
                    if m.sum() < 5:
                        continue
                    uu = np.sort(cen[small][m] @ d)
                    q = np.diff(uu) / p
                    regular = np.mean((np.round(q) >= 1) & (np.abs(q - np.round(q)) < 0.2)) if len(q) else 0
                    if regular < 0.7:
                        continue
                    # most members wins; near-ties go to the row nearest the prediction
                    key = (m.sum() - 3.0 * abs(vc - c_pred) / p)
                    if best is None or key > best[0]:
                        best = (key, vc)
                if best is not None:
                    members = small & (np.abs(v - best[1]) < 0.3 * p)
                    pts = cen[members].astype(np.float32)
                    span = np.ptp(pts @ d)
                    if len(pts) >= 8 and span > 10 * p:
                        vx, vy, px, py = cv2.fitLine(pts, cv2.DIST_HUBER, 0, 0.01, 0.01).ravel()
                        if vx < 0:
                            vx, vy = -vx, -vy
                        t = math.atan2(vy, vx)
                        if abs(t - self.theta) < math.radians(1.5):
                            self.theta = t
                    d, nrm = line_frame(self.theta)
                    self.c = float(np.median(cen[members] @ nrm))
                    if abs(self.c - c_pred) > 0.5 * p:
                        st["jumped"] = True
        if not members.any():
            self.c = c_pred
        du = float(shift[0] * d[0] + shift[1] * d[1])

        # 3. sprocket holes that are clearly separate (not smeared together)
        spr_u, spr_w = [], []
        if members.any():
            sel = members & (stt[:, 2] < 0.95 * p)
            spr_u = np.sort(cen[sel] @ d)
            spr_w = stt[sel, 2]
        # margin: ignore holes cut by the edge of the box
        margin = 1.0 * self.pitch
        corners = np.array([[0, 0], [self.w, 0], [0, self.h], [self.w, self.h]]) @ d
        ulo, uhi = corners.min() + margin, corners.max() - margin
        spr_u = np.array([u for u in spr_u if ulo < u < uhi])
        if len(spr_u) >= 6:
            dd = np.diff(spr_u)
            dd = dd[(dd > 0.8 * self.pitch) & (dd < 1.2 * self.pitch)]
            if len(dd) >= 4:
                self.pitch = 0.9 * self.pitch + 0.1 * float(np.median(dd))

        # sanity of the motion estimate. Where the tape pattern repeats (a run
        # of the same character, blank tape) the measurement can be off by a
        # whole column, and a hand can't change speed by that much between two
        # frames. So pick the reading that agrees with the speed just before.
        if self.anchor_u is not None:
            if resp < 0.15:
                du = self.vel
            else:
                du += round((self.vel - du) / self.pitch) * self.pitch
        self.vel = du

        # 4. keep a column anchor locked onto the sprocket holes
        if self.anchor_u is None:
            if len(spr_u) == 0:
                self.status = {"no_sprockets": True, "lost": False}
                return self.status
            mid = (ulo + uhi) / 2
            self.anchor_u = float(spr_u[np.argmin(np.abs(spr_u - mid))])
            self.anchor_k = 0
        else:
            pred = self.anchor_u + du
            if len(spr_u):
                j = int(np.argmin(np.abs(spr_u - pred)))
                err = spr_u[j] - pred
                if abs(err) < 0.4 * self.pitch:
                    self.anchor_u = float(spr_u[j])
                elif resp < 0.15:
                    st["lost"] = True
                    self.anchor_u = pred
                else:
                    self.anchor_u = pred
            else:
                self.anchor_u = pred
            if st["lost"]:
                self.segment += 1
                self.lost_events += 1
                self.anchor_k = 0
            # move the anchor towards the middle so it never leaves the view
            mid = (ulo + uhi) / 2
            n = round((mid - self.anchor_u) / self.pitch)
            self.anchor_u += n * self.pitch
            self.anchor_k += n
            if len(spr_u):
                j = int(np.argmin(np.abs(spr_u - self.anchor_u)))
                if abs(spr_u[j] - self.anchor_u) < 0.3 * self.pitch:
                    self.anchor_u = float(spr_u[j])

        # 5. column positions in this frame (fit to sprockets when possible)
        ks = np.arange(math.ceil((ulo - self.anchor_u) / self.pitch),
                       math.floor((uhi - self.anchor_u) / self.pitch) + 1)
        upos = self.anchor_u + ks * self.pitch
        if len(spr_u) >= 4:
            kk = np.round((spr_u - self.anchor_u) / self.pitch)
            res = spr_u - (self.anchor_u + kk * self.pitch)
            ok = np.abs(res) < 0.3 * self.pitch
            if ok.sum() >= 4:
                A = np.stack([np.ones(ok.sum()), kk[ok]], 1)
                coef, *_ = np.linalg.lstsq(A, spr_u[ok], rcond=None)
                upos = coef[0] + ks * coef[1]

        # 6. read the data lanes at each column
        speed = abs(du) / self.pitch          # columns per frame
        st.update(speed=speed, resp=resp, nspr=len(spr_u), pitch=self.pitch,
                  theta=self.theta, segment=self.segment, k_center=self.anchor_k)
        if sample and speed < 1.2:
            weight = 1.0 / (1.0 + 3.0 * speed)
            paper = float(np.median(r))
            span = max(cal["hole"] - paper, 20.0)
            lanes = np.array(cal["lanes"]) * self.pitch
            pts = []
            for u in upos:
                base = u * d + self.c * nrm
                for lv in lanes:
                    pts.append(base + lv * nrm)
            pts = np.array(pts, np.float32)
            if len(pts):
                sm = cv2.blur(r, (3, 3))
                vals = cv2.remap(sm, pts[:, 0].reshape(-1, 1), pts[:, 1].reshape(-1, 1),
                                 cv2.INTER_LINEAR).astype(np.float32).ravel()
                vals = (vals - paper) / span
                vals = vals.reshape(len(upos), len(lanes))
                # is an edge of the tape outside the light? Then its lanes read
                # darker than paper all along the view. (A stain darkens a
                # patch across all lanes instead, so compare with the middle.)
                if len(vals) >= 8:
                    med = np.median(vals, axis=0)
                    middle = float(np.median(med[1:-1]))
                    dark = [i for i in (0, len(med) - 1) if med[i] < -0.35 and med[i] < middle - 0.3]
                    if dark:
                        st["dark_edge"] = "top" if dark[0] == 0 else "bottom"
                        vals = vals[:0]          # don't record misleading readings
                mid, half = (ulo + uhi) / 2, (uhi - ulo) / 2
                for k, u, row in zip(ks, upos, vals):
                    # trust the middle of the view most: the edges suffer from
                    # lens distortion and the tape bending
                    wpos = max(1.0 - ((u - mid) / half) ** 2, 0.02)
                    key = (self.segment, int(self.anchor_k + k))
                    e = self.cols.get(key)
                    if e is None:
                        e = self.cols[key] = [0.0, np.zeros(len(lanes)), 0, 0.0]
                    e[0] += weight * wpos
                    e[1] += weight * wpos * row
                    e[2] += 1
                    e[3] = max(e[3], wpos)
                self.seg_motion[self.segment] = self.seg_motion.get(self.segment, 0.0) + du
        st["upos"] = upos
        st["ks"] = ks + self.anchor_k
        st["d"], st["nrm"] = d, nrm
        st["c"] = self.c
        self.status = st
        return st

    # ---- results ----
    def columns(self):
        """Columns in the order they passed the camera (reading order), with
        segments stitched where tracking was lost. Each item:
        (segment, k, levels[lanes], nsamples)."""
        segs = {}
        for (s, k), (sw, swv, n, best) in self.cols.items():
            # skip columns only ever glimpsed at the edge of the view
            if n >= 2 and best > 0.3:
                segs.setdefault(s, []).append((s, k, swv / sw, n))
        out = []
        for s in sorted(segs):
            cols = sorted(segs[s], key=lambda c: c[1])
            # columns that were never read properly become a gap marker
            filled = []
            for c in cols:
                if filled and c[1] - filled[-1][1] > 1:
                    filled.append(GAP)
                filled.append(c)
            cols = filled
            # moving towards +x means the column in the middle has a falling k
            if self.seg_motion.get(s, 0.0) > 0:
                cols = cols[::-1]
            out = stitch(out, cols, self.cal["lanes"])
        return out


def stitch(a, b, lanes, max_overlap=160):
    """Join two runs of columns. After a tracking break the new run starts with
    columns already read, so find the overlap and drop the repeat."""
    if not a or not b:
        return a + b
    ca = [bits_of(c) for c in a[-max_overlap:]]
    cb = [bits_of(c) for c in b[:max_overlap]]
    best = (0, 0.0)
    for o in range(4, min(len(ca), len(cb)) + 1):
        m = sum(x == y for x, y in zip(ca[-o:], cb[:o])) / o
        if m >= 0.85 and o * m > best[0] * best[1]:
            best = (o, m)
    if best[0]:
        return a + b[best[0]:]
    return a + [GAP] + b


GAP = ("gap", 0, None, 0)


def bits_of(col, cut=0.5):
    if col[2] is None:
        return None
    return "".join("1" if x > cut else "0" for x in col[2])


# --------------------------------------------------------------------------
# decoding
# --------------------------------------------------------------------------

def bit_strings(columns, cut=0.5):
    """'1'/'0' per lane (lane order = top to bottom of the picture), plus a
    per-column confidence (0 = coin flip, 1 = clear)."""
    res = []
    for s, k, lev, n in columns:
        if lev is None:
            res.append((s, k, None, 0.0, 0))
            continue
        bits = "".join("1" if x > cut else "0" for x in lev)
        conf = float(np.min(np.clip(np.abs(lev - cut) / cut, 0, 1)))
        res.append((s, k, bits, conf, n))
    return res


def code_value(bits, lanes, flip):
    """Returns None for a gap marker.
Map lane bits to a 7-bit code. Channel 1 (lowest bit) is the outer lane
    on the side of the sprocket row with fewer lanes; flip=True swaps sides."""
    if bits is None:
        return None
    above = [i for i, l in enumerate(lanes) if l < 0]
    below = [i for i, l in enumerate(lanes) if l > 0]
    # lanes ordered from the outer edge of the small side across to the other edge
    if len(above) <= len(below):
        order = above + below            # top edge first
    else:
        order = list(reversed(below)) + list(reversed(above))  # bottom edge first
    if flip:
        order = list(reversed(order))
    v = 0
    for bitno, lane in enumerate(order):
        if bits[lane] == "1":
            v |= 1 << bitno
    return v


DK = {0x5B: "Æ", 0x5C: "Ø", 0x5D: "Å", 0x7B: "æ", 0x7C: "ø", 0x7D: "å"}


def to_text(codes, danish=False):
    out = []
    for v in codes:
        if v is None:
            out.append(" [...] ")
            continue
        if v in (0, 0x7F):           # blank tape / rubout: ignored by readers
            continue
        if danish and v in DK:
            out.append(DK[v])
        elif v in (10, 13, 9) or 32 <= v < 127:
            out.append(chr(v))
        else:
            out.append("¿")     # unprintable
    return "".join(out).replace("\r\n", "\n").replace("\r", "\n")


WORDS = set("""THE AND FOR ARE BUT NOT YOU ALL ANY CAN HAD HER WAS ONE OUR OUT HAS HIS
HOW ITS NEW NOW OLD SEE TWO WHO DID LET PUT SAY SHE TOO USE THAT WITH HAVE THIS WILL
FROM THEY BEEN WERE WHAT WHEN YOUR SAID EACH WHICH THEIR THERE OTHER ABOUT INTO THAN
THEN THEM THESE SOME TIME ONLY OVER ALSO AFTER FIRST WELL WHERE JUST DOES END BEGIN
PROGRAM CONST TYPE VAR PROCEDURE FUNCTION ARRAY RECORD REAL INTEGER BOOLEAN CHAR
WHILE REPEAT UNTIL CASE ELSE GOTO LABEL READ READLN WRITE WRITELN DIV MOD
INPUT OUTPUT PRINT INPUT NEXT GOSUB RETURN STOP DATA DIM REM CALL SUBROUTINE
CONTINUE FORMAT DIMENSION COMMON IF DO TO OF IN ON OR AT BY IS IT BE AS AN
OG DET ER EN AT DEN TIL PAA FOR MED SOM HAR IKKE VAR DE KAN EN ET""".split())


def score_text(t):
    if not t:
        return 0.0
    import re
    words = re.findall(r"[A-Za-z]{2,}", t)
    hits = sum(1 for w in words if w.upper() in WORDS)
    bad = sum(1 for ch in t if ch == "¿") / len(t)
    common = sum(1 for ch in t if ch.isalnum() or ch in " \n.,;:=()") / len(t)
    return common - 3 * bad + 20.0 * hits / len(t)


def decode(columns, lanes, danish=False):
    """Try both bit orders and both reading directions; return the variants
    best first as (score, name, text, codes)."""
    bs = bit_strings(columns)
    variants = []
    for flip in (False, True):
        codes = [code_value(b, lanes, flip) for _, _, b, _, _ in bs]
        for rev in (False, True):
            cc = codes[::-1] if rev else codes
            txt = to_text(cc, danish)
            # judge on the best-looking stretch, so a leader with punched
            # lettering (which decodes as junk) doesn't decide the choice
            win = [to_text(cc[i:i + 150], danish) for i in range(0, max(len(cc) - 75, 1), 75)]
            sc = max(score_text(w) for w in win) if win else 0.0
            name = "%s bit order, %s" % ("flipped" if flip else "standard",
                                         "read backwards" if rev else "as fed")
            variants.append((sc, name, txt, cc))
    variants.sort(key=lambda x: -x[0])
    return variants


def save_results(path_base, reader_or_cols, lanes, danish=False, quiet=False):
    cols = reader_or_cols.columns() if isinstance(reader_or_cols, Reader) else reader_or_cols
    bs = bit_strings(cols)
    with open(path_base + ".jsonl", "w") as f:
        f.write(json.dumps({"lanes": lanes}) + "\n")
        for (s, k, lev, n), (_, _, bits, conf, _) in zip(cols, bs):
            if lev is None:
                f.write(json.dumps({"gap": True}) + "\n")
                continue
            f.write(json.dumps({"seg": s, "k": k, "bits": bits, "conf": round(conf, 3),
                                "n": n, "levels": [round(float(x), 3) for x in lev]}) + "\n")
    variants = decode(cols, lanes, danish)
    with open(path_base + ".txt", "w", encoding="utf-8") as f:
        f.write(variants[0][2])
    if not quiet:
        weak = sum(1 for b in bs if b[2] is not None and b[3] < 0.3)
        gaps = sum(1 for b in bs if b[2] is None)
        print("\n%d columns read, %d uncertain, %d possible gap(s) marked [...]."
              % (len(bs) - gaps, weak, gaps))
        for sc, name, txt, _ in variants:
            print("  %-40s score %.2f : %s" % (name, sc, txt[:70].replace("\n", "|")))
        print("Saved %s.jsonl and %s.txt (%s)" % (path_base, path_base, variants[0][1]))
    return variants


def load_columns(path):
    cols, lanes = [], None
    with open(path) as f:
        for line in f:
            o = json.loads(line)
            if "lanes" in o:
                lanes = o["lanes"]
                continue
            if o.get("gap"):
                cols.append(GAP)
                continue
            cols.append((o["seg"], o["k"], np.array(o["levels"]), o["n"]))
    return cols, lanes


# --------------------------------------------------------------------------
# user interface
# --------------------------------------------------------------------------

_ncols = [0]
_speed = [0.0]


def draw_ui(frame, cal, reader, st, text_tail, paused, msg, fps, ncols=None):
    x, y, w, h = cal["roi"]
    vis = frame.copy()
    cv2.rectangle(vis, (x, y), (x + w, y + h), (255, 200, 0), 2)
    if st and "upos" in st:
        d, nrm, c = st["d"], st["nrm"], st["c"]
        lanes = np.array(cal["lanes"]) * st["pitch"]
        for u in st["upos"]:
            p = u * d + c * nrm + np.array([x, y])
            cv2.circle(vis, (int(p[0]), int(p[1])), 2, (0, 255, 255), -1)
            for lv in lanes:
                q = p + lv * nrm
                cv2.circle(vis, (int(q[0]), int(q[1])), 1, (0, 0, 255), -1)

    H, W = vis.shape[:2]
    fs = W / 1280.0                       # font scale follows the picture size
    ph = int(150 * fs)
    panel = np.zeros((ph, W, 3), np.uint8)
    raw = st.get("speed", 0.0) if st else 0.0
    _speed[0] = 0.7 * _speed[0] + 0.3 * raw     # smooth the needle a little
    speed = _speed[0]
    frac = min(speed / (PACE_MAX * 1.3), 1.0)
    if speed < PACE_GOOD:
        col, word = (60, 200, 60), "GOOD"
    elif speed < PACE_MAX:
        col, word = (0, 200, 255), "OK - don't go faster"
    else:
        col, word = (40, 40, 230), "TOO FAST - slow down"
    bw = W - int(40 * fs)
    x0, y0, y1 = int(20 * fs), int(15 * fs), int(45 * fs)
    cv2.rectangle(panel, (x0, y0), (x0 + bw, y1), (70, 70, 70), -1)
    cv2.rectangle(panel, (x0, y0), (x0 + int(bw * frac), y1), col, -1)
    for lim in (PACE_GOOD, PACE_MAX):
        xx = x0 + int(bw * lim / (PACE_MAX * 1.3))
        cv2.line(panel, (xx, y0 - 5), (xx, y1 + 5), (255, 255, 255), max(1, int(fs)))
    cv2.putText(panel, "Pace: %4.1f characters/s   %s" % (speed * fps, word),
                (x0, int(78 * fs)), cv2.FONT_HERSHEY_SIMPLEX, 0.75 * fs, col, max(1, int(2 * fs)))
    if ncols is not None:
        _ncols[0] = ncols
    info = "characters read: %d" % _ncols[0]
    if reader is not None and reader.lost_events:
        info += "   tracking breaks: %d" % reader.lost_events
    if paused:
        info += "   [PAUSED - space to resume]"
    if msg:
        info = msg
    warn = "OUT OF THE LIGHT" in info
    cv2.putText(panel, info, (x0, int(108 * fs)), cv2.FONT_HERSHEY_SIMPLEX, 0.6 * fs,
                (60, 60, 255) if warn else (220, 220, 220), max(1, int(2 * fs if warn else fs)))
    ascii_tail = "".join(ch if 32 <= ord(ch) < 127 else "?" for ch in text_tail[-90:])
    cv2.putText(panel, ascii_tail, (x0, int(138 * fs)), cv2.FONT_HERSHEY_SIMPLEX, 0.6 * fs,
                (255, 255, 255), max(1, int(fs)))
    return np.vstack([vis, panel])


def live_text(cols, lanes, n=200):
    cols = cols[-n:]
    if not cols:
        return ""
    v = decode(cols, lanes, danish=False)
    return v[0][2].replace("\n", " | ")


def open_source(args):
    if args.video:
        cap = cv2.VideoCapture(args.video)
        fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        return cap, fps, False
    api = cv2.CAP_AVFOUNDATION if sys.platform == "darwin" else cv2.CAP_ANY
    cap = cv2.VideoCapture(args.camera, api)
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, args.width)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, args.height)
    cap.set(cv2.CAP_PROP_FPS, 30)
    if not cap.isOpened():
        sys.exit("Could not open camera %d. Try --list-cameras, and check that Terminal "
                 "may use the camera (System Settings > Privacy & Security > Camera)." % args.camera)
    return cap, 30.0, True


def list_cameras():
    api = cv2.CAP_AVFOUNDATION if sys.platform == "darwin" else cv2.CAP_ANY
    found = False
    for i in range(6):
        cap = cv2.VideoCapture(i, api)
        if not cap.isOpened():
            continue
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1920)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 1080)
        ok, f = cap.read()
        for _ in range(10):        # let exposure settle
            ok, f = cap.read()
        if ok:
            found = True
            name = "camera_%d.jpg" % i
            cv2.imwrite(name, f)
            print("camera %d: %dx%d  (snapshot saved as %s)" % (i, f.shape[1], f.shape[0], name))
        cap.release()
    if not found:
        print("No cameras found. Check camera permission for Terminal.")


class Session:
    """Keeps what has been read so far, also across re-calibrations."""

    def __init__(self):
        self.done = []        # columns from earlier readers, in reading order
        self.reader = None
        self.lanes = None

    def start(self, cal):
        self.finish()
        self.reader = Reader(cal)
        self.lanes = cal["lanes"]

    def finish(self):
        if self.reader is not None:
            self.done = stitch(self.done, self.reader.columns(), self.lanes)
            self.reader = None

    def columns(self):
        if self.reader is None:
            return self.done
        return stitch(self.done, self.reader.columns(), self.lanes)


def select_roi(frame):
    print("Drag a box over the lit part of the tape (only the tape), then press Enter.")
    scale = min(1.0, 1300.0 / frame.shape[1])
    small = cv2.resize(frame, None, fx=scale, fy=scale) if scale < 1 else frame
    r = cv2.selectROI("Select tape area - drag, then Enter", small, showCrosshair=False)
    cv2.destroyWindow("Select tape area - drag, then Enter")
    if r[2] < 10 or r[3] < 10:
        print("No box was drawn. Click and drag on the picture with the mouse, then press Enter.")
        return None
    roi = tuple(int(round(v / scale)) for v in r)
    print("Box:", ",".join(map(str, roi)), " (you can reuse it with --roi %s)" % ",".join(map(str, roi)))
    return roi


def run(args):
    cap, fps, live = open_source(args)
    headless = args.headless
    cal = None
    if os.path.exists(args.calibration) and not args.recalibrate:
        with open(args.calibration) as f:
            cal = json.load(f)
        print("Loaded calibration:", describe_cal(cal))
    roi = tuple(cal["roi"]) if cal else None
    if args.roi:
        new = tuple(int(v) for v in args.roi.split(","))
        if new != roi:
            cal = None   # new box: calibrate again
        roi = new
    if cal is None and args.video and roi is not None:
        cal = calibrate_from_video(args.video, roi, args.rotate180)
        print("Calibrated:", describe_cal(cal))
        with open(args.calibration, "w") as f:
            json.dump(cal, f, indent=1)

    if headless and cal is None:
        sys.exit("--headless needs a saved calibration or --video with --roi")
    sess = Session()
    if cal:
        sess.start(cal)
    recent = []
    paused = False
    msg, msg_until = "", 0.0
    writer = None
    last_save = time.time()
    last_beep = 0.0
    t_last = time.time()
    fps_meas = fps
    tail = ""
    nframe = 0
    win = "Tape reader  (q quit, space pause, c calibrate, r new box)"
    if args.out:
        print("Results are saved to %s.txt and %s.jsonl (every 5 s and on exit)." % (args.out, args.out))
    if not headless:
        print("Click once on the camera window so it gets the keys. Ctrl-C here also stops and saves.")
    proc_fps, t_proc, last_status = 0.0, time.time(), 0.0

    try:
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            nframe += 1
            if args.rotate180:
                frame = cv2.rotate(frame, cv2.ROTATE_180)
            if args.record:
                if writer is None:
                    writer = cv2.VideoWriter(args.record, cv2.VideoWriter_fourcc(*"mp4v"), fps,
                                             (frame.shape[1], frame.shape[0]))
                writer.write(frame)
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            recent = (recent + [gray])[-10:]
            if live:
                now = time.time()
                fps_meas = 0.9 * fps_meas + 0.1 / max(now - t_last, 1e-3)
                t_last = now

            if roi is None:
                if headless:
                    sys.exit("--headless needs --roi x,y,w,h")
                roi = select_roi(frame)
                if roi is None:
                    continue
                cal = None
                sess.finish()
                if args.video:
                    cal = calibrate_from_video(args.video, roi, args.rotate180)
                    print("Calibrated:", describe_cal(cal))
                    sess.start(cal)

            st = {}
            reader = sess.reader
            if reader is not None and not paused:
                st = reader.step(gray)
                if st.get("lost"):
                    msg, msg_until = "Lost track - pull the tape back a few cm and carry on", time.time() + 3
                if st.get("dark_edge"):
                    msg = ("TAPE OUT OF THE LIGHT at the %s edge - guide it back, then pull back "
                           "a few cm and carry on" % st["dark_edge"])
                    msg_until = time.time() + 2
                    if time.time() - last_beep > 1.0:
                        print("\a\n " + msg, flush=True)
                        last_beep = time.time()
                if live and st.get("speed", 0) > PACE_MAX and time.time() - last_beep > 1.0:
                    print("\a", end="", flush=True)    # terminal bell
                    last_beep = time.time()
                if args.out and time.time() - last_save > 5:
                    save_results(args.out, sess.columns(), sess.lanes, args.danish, quiet=True)
                    last_save = time.time()

            now = time.time()
            proc_fps = 0.9 * proc_fps + 0.1 / max(now - t_proc, 1e-3)
            t_proc = now
            if now - last_status > 2 and sess.reader is not None:
                print("\r pace %4.1f chars/s | processing %4.1f frames/s | %d characters read   "
                      % (st.get("speed", 0) * fps_meas, proc_fps, len(sess.columns())), end="", flush=True)
                last_status = now

            if headless:
                continue

            if nframe % 6 == 0 and sess.lanes:
                tail = live_text(sess.columns()[-200:], sess.lanes)
            if cal is None:
                m = "Hold a well-punched stretch of tape still in the box and press c"
            else:
                m = msg if time.time() < msg_until else ""
            ui = draw_ui(frame, cal or {"roi": list(roi), "lanes": []}, reader, st, tail,
                         paused, m, fps_meas, len(sess.columns()) if nframe % 6 == 0 else None)
            scale = min(1.0, 1400.0 / ui.shape[1])
            if scale < 1:
                ui = cv2.resize(ui, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
            cv2.imshow(win, ui)
            key = cv2.waitKey(1) & 0xFF
            if key in (ord("q"), ord("Q"), 27):
                break
            elif key == ord(" "):
                paused = not paused
                if reader is not None and not paused:
                    reader.reset_tracking()      # the tape may have moved while paused
                    reader.segment += 1
            elif key == ord("r"):
                roi = None
            elif key == ord("c"):
                try:
                    cal = auto_calibrate(recent[-6:], roi)
                    with open(args.calibration, "w") as f:
                        json.dump(cal, f, indent=1)
                    sess.start(cal)
                    msg, msg_until = "Calibrated: " + describe_cal(cal), time.time() + 6
                except Exception as e:
                    msg, msg_until = "Calibration failed: %s" % e, time.time() + 6
                print(msg)

    except KeyboardInterrupt:
        print("\nStopping and saving...")

    cap.release()
    if writer is not None:
        writer.release()
    if not headless:
        cv2.destroyAllWindows()
    sess.finish()
    if sess.lanes and args.out:
        save_results(args.out, sess.done, sess.lanes, args.danish)


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "decode":
        ap = argparse.ArgumentParser(prog="tapereader.py decode")
        ap.add_argument("cmd")
        ap.add_argument("jsonl")
        ap.add_argument("--danish", action="store_true", help="show [ \\ ] { | } as Æ Ø Å æ ø å")
        a = ap.parse_args()
        cols, lanes = load_columns(a.jsonl)
        save_results(a.jsonl.rsplit(".", 1)[0], cols, lanes, a.danish)
        return
    ap = argparse.ArgumentParser(description="Read punched paper tape from a camera.")
    ap.add_argument("--camera", type=int, default=0, help="camera number (see --list-cameras)")
    ap.add_argument("--list-cameras", action="store_true")
    ap.add_argument("--video", help="read a recorded video instead of a camera")
    ap.add_argument("--out", default="tape", help="output name (default: tape)")
    ap.add_argument("--record", help="also save the raw camera video to this .mp4 file")
    ap.add_argument("--width", type=int, default=1920)
    ap.add_argument("--height", type=int, default=1080)
    ap.add_argument("--rotate180", action="store_true", help="turn the picture upside down")
    ap.add_argument("--calibration", default=CAL_FILE)
    ap.add_argument("--recalibrate", action="store_true", help="ignore the saved calibration")
    ap.add_argument("--danish", action="store_true", help="show [ \\ ] { | } as Æ Ø Å æ ø å")
    ap.add_argument("--headless", action="store_true", help="no window (needs --roi)")
    ap.add_argument("--roi", help="tape box as x,y,w,h")
    args = ap.parse_args()
    if args.list_cameras:
        list_cameras()
        return
    run(args)


if __name__ == "__main__":
    main()
