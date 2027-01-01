"""Family audit: find kissing and nudity, let the user decide per scene, blur and silence the approved shots cut to cut.

Flow for a title queued with "family" on (library_processing):
  1. audit(): frames at 2 fps (GPU decode when possible) scored by CLIP on the GPU against kissing / nudity /
     revealing prompts and many neutral decoys (what fooled earlier versions: text on black, arms, hands, a hospital
     bed, faces close while talking ...). A frame >= SEED starts a scene; frames >= SUPPORT nearby extend it and must
     number MIN_SUPPORT (a single strong nudity frame is enough: the strip-club shot in The Town was one frame).
     Every counted frame must also match its prompts absolutely (ABS_MIN), so a frame nothing fits can't win by default.
     Each scene is widened to the shot cuts around it, so a blur always covers the whole shot.
  2. The title is HELD (never published). The Now page lists it; the review page shows each scene as a frame strip with
     Blur / Keep, and "Add a scene" covers misses. Nothing changes until every scene is decided.
  3. render(): only the stretch between the clean keyframes around each approved shot is re-encoded (same codec,
     HDR10 metadata kept, no B-frames, headers in-band); after it the film's own headers are re-sent; everything else is
     stream-copied bit-identical. Verify: same frame count, clean decode across every join, identical frames outside.
     mute(): every audio track is silent for the blurred time, its length unchanged.
  4. proof(): a dense sheet (4 fps, each blurred range +/- 10 s) from the FINAL file; published only after approval.

Calibration (The Town, 2026-11-27, every candidate checked by eye): all 8 real scenes found (3 kisses, strip club,
lingerie, underwear, a bed scene, a shower) with 5 false alarms in 2 h, from 96 with the first prompt set.
Detection never decides alone. Model: open_clip ViT-B-32 laion2b (downloaded once to the Hugging Face cache)."""
import json
import re
import subprocess
import time
from pathlib import Path

import agent

FPS = 2                      # scan rate (the calibration rate)
CROPS = 4                    # squares across the picture width scored besides CLIP's own centre view
GAP = 4.0                    # supporting frames closer than this belong to one scene
EDGE = 0.005                 # timestamps are rounded to 1 ms: start a hair before the cut, end a hair before the next one
SHEET_FPS = 4
SEED, SUPPORT, MIN_SUPPORT, ABS_MIN = 0.6, 0.35, 2, 0.22
PROMPTS = {
    "kiss": ["two people kissing on the lips", "a couple kissing passionately", "a romantic kiss"],
    "nudity": ["a topless woman", "a naked woman", "a naked man", "a nude body", "a woman with bare breasts",
               "a stripper dancing on a pole"],
    "revealing": ["a woman in lingerie", "a woman in a bra", "a woman in underwear", "a woman in a bikini",
                  "a woman in a very revealing outfit"],
    "neutral": ["two people talking face to face", "a person drinking from a bottle", "two people looking at each other",
                "people hugging", "a close-up of a face", "a person smiling", "people sitting at a table",
                "a man holding a gun", "a police officer", "a street", "a building", "a car", "a dark room",
                "a woman wearing a dress", "a woman wearing a jacket", "a crowd of people", "a garden",
                "white text on a black background", "movie credits", "a black screen", "a person's arm", "a hand",
                "a woman lying in a hospital bed", "a woman in a black top", "a man in a uniform", "two people fighting",
                "a man and a woman talking closely", "a man whispering to a woman", "a parent hugging a child",
                "a woman covering her face", "a person on the floor", "people at a party",
                "a man and a woman flirting at a bar"],
}
KINDS = ("kiss", "nudity", "revealing")


def available():
    """The optional detection packages are installed (checked without loading them)."""
    import importlib.util
    return all(importlib.util.find_spec(m) for m in ("torch", "open_clip"))


# ---------------------------------------------------------------- detection
def _models():
    import open_clip
    import torch
    dev = "cuda" if torch.cuda.is_available() else "cpu"
    model, _, pre = open_clip.create_model_and_transforms("ViT-B-32", pretrained="laion2b_s34b_b79k", device=dev)
    model.eval()
    tok = open_clip.get_tokenizer("ViT-B-32")
    labels = [(g, p) for g, ps in PROMPTS.items() for p in ps]
    with torch.no_grad():
        tf = model.encode_text(tok([p for _, p in labels]).to(dev))
        tf /= tf.norm(dim=-1, keepdim=True)
    return dev, model, pre, labels, tf


def _frames(video, w=640, h=360):
    """(index, RGB array) at FPS, GPU-decoded when the build supports it."""
    import numpy as np
    base = ["ffmpeg", "-v", "error"]
    tail = ["-i", str(video), "-map", "0:v:0", "-vf",
            # round=up: frame i is the picture on screen at i/FPS. The default (near) gives one 0.25 s later, which put
            # a scene's start before its own cut and blurred the whole shot before it (Hotel Mumbai 23:41, 2026-12-25)
            f"fps={FPS}:round=up,scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2",
            "-pix_fmt", "rgb24", "-f", "rawvideo", "-"]
    for hw in (["-hwaccel", "cuda"], []):
        p = subprocess.Popen(base + hw + tail, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=agent.NO_CF)
        i = 0
        while True:
            buf = p.stdout.read(w * h * 3)
            if len(buf) < w * h * 3:
                break
            yield i, np.frombuffer(buf, np.uint8).reshape(h, w, 3)
            i += 1
        p.wait()
        if i:                                   # decoded with this method: done; otherwise retry on the CPU
            return


def views(a, n=CROPS):
    """The frame as CLIP sees it (its own centre square) plus n squares of the picture height spanning the full width,
    letterbox bars trimmed: CLIP's centre crop alone never sees the outer ~45% of a 2.39:1 film (a kiss at the edge)."""
    import numpy as np
    lit = np.where(a.max(axis=(1, 2)) > 24)[0]
    pic = a[lit[0]:lit[-1] + 1] if len(lit) and lit[-1] - lit[0] >= a.shape[0] // 2 else a   # dark frame: keep it whole
    h, w = pic.shape[:2]
    xs = sorted({round(i * (w - h) / (n - 1)) for i in range(n)}) if w > h else []
    return [a] + [np.ascontiguousarray(pic[:, x:x + h]) for x in xs]


def score(video, progress=None):
    """-> per frame {"t", <kind>: group probability, <kind>_abs: best absolute similarity}, the highest over views()."""
    import torch
    from PIL import Image
    dev, model, pre, labels, tf = _models()
    groups = {g: [i for i, (gg, _) in enumerate(labels) if gg == g] for g in KINDS}
    rows, batch = [], []

    def flush():
        crops = [(i, v) for i, a in batch for v in views(a)]
        imgs = torch.stack([pre(Image.fromarray(v)) for _, v in crops]).to(dev)
        with torch.no_grad():
            f = model.encode_image(imgs)
            f /= f.norm(dim=-1, keepdim=True)
            sims = (f @ tf.T)
            pr = (100 * sims).softmax(dim=-1).cpu().numpy()
            sims = sims.cpu().numpy()
        best = {}
        for (i, _), p, s in zip(crops, pr, sims):
            row = best.setdefault(i, {"t": i / FPS})
            for g, ix in groups.items():
                row[g] = max(row.get(g, 0.0), round(float(p[ix].sum()), 3))
                row[g + "_abs"] = max(row.get(g + "_abs", 0.0), round(float(s[ix].max()), 3))
        rows.extend(best[i] for i, _ in batch)
        batch.clear()
    for i, a in _frames(video):
        batch.append((i, a))
        if len(batch) == 32:                            # x5 views = 160 images per GPU batch
            flush()
            if progress:
                progress(i / FPS)
    if batch:
        flush()
    return rows


def scenes(rows, want=KINDS):
    """Scored frames -> candidate scenes [{"from", "to", "kinds", "peak"}], earliest first (see the module notes)."""
    found = []
    for g in want:
        groups, cur = [], None
        for r in rows:
            if r[g] < SUPPORT or r[g + "_abs"] < ABS_MIN:
                continue
            if cur and r["t"] - cur[-1]["t"] <= GAP:
                cur.append(r)
            else:
                cur = [r]
                groups.append(cur)
        for grp in groups:
            peak = max(r[g] for r in grp)
            if peak >= SEED and (len(grp) >= MIN_SUPPORT or (g == "nudity" and peak >= 0.97)):
                found.append({"from": grp[0]["t"], "to": grp[-1]["t"], "kinds": [g], "peak": peak})
    out = []
    for s in sorted(found, key=lambda x: x["from"]):           # kinds overlapping in time become one scene
        if out and s["from"] - out[-1]["to"] <= GAP:
            out[-1]["to"] = max(out[-1]["to"], s["to"])
            out[-1]["kinds"] = sorted(set(out[-1]["kinds"]) | set(s["kinds"]))
            out[-1]["peak"] = max(out[-1]["peak"], s["peak"])
        else:
            out.append(dict(s))
    return out


def cuts(video, a, b):
    """Shot-cut times between a and b (ffmpeg scdet on a small decode)."""
    p = subprocess.run(["ffmpeg", "-hide_banner", "-hwaccel", "cuda", "-ss", f"{max(0, a)}", "-t", f"{b - max(0, a)}",
                        "-i", str(video), "-map", "0:v:0", "-vf", "scale=640:360,scdet=threshold=6:sc_pass=1,metadata=print:file=-",
                        "-f", "null", "-"], capture_output=True, text=True, creationflags=agent.NO_CF)
    return [max(0, a) + float(x) for x in re.findall(r"lavfi\.scd\.time=([\d.]+)", p.stdout)]


def shot_range(video, a, b):
    """Widen [a, b] to exactly the shots it touches: from the cut before a to the cut after b, searching 30 s each way."""
    c = cuts(video, a - 30, b + 30)
    start = max([x for x in c if x <= a + EDGE], default=max(0.0, a - 2))
    end = min([x for x in c if x > b + EDGE], default=b + 2)
    return round(max(0.0, start - EDGE), 3), round(end - EDGE, 3)


# ---------------------------------------------------------------- frame strips (review UI + final proof)
def strip(video, a, b, out, n=6, w=320, h=180):
    """n frames evenly across [a, b] side by side -> JPEG at out."""
    from PIL import Image
    times = [a + (b - a) * (i + .5) / n for i in range(n)]
    sheet = Image.new("RGB", (w * n, h))
    for i, t in enumerate(times):
        p = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{t}", "-i", str(video), "-frames:v", "1", "-vf", f"scale={w}:{h}",
                            "-pix_fmt", "rgb24", "-f", "rawvideo", "-"], capture_output=True, creationflags=agent.NO_CF)
        if len(p.stdout) >= w * h * 3:
            sheet.paste(Image.frombytes("RGB", (w, h), p.stdout[:w * h * 3]), (i * w, 0))
    sheet.save(out, quality=82)
    return out


def proof(video, ranges, out, w=240, h=135, cols=8):
    """Dense sheet from the FINAL file: every blurred range +/- 10 s at SHEET_FPS, one band per range, blurred frames
    marked red. -> path."""
    from PIL import Image, ImageDraw
    bands = []
    for a, b in ranges:
        times = [round(a - 10 + i / SHEET_FPS, 2) for i in range(int((b - a + 20) * SHEET_FPS) + 1)]
        tiles = []
        for t in times:
            p = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{max(0, t)}", "-i", str(video), "-frames:v", "1",
                                "-vf", f"scale={w}:{h}", "-pix_fmt", "rgb24", "-f", "rawvideo", "-"], capture_output=True,
                               creationflags=agent.NO_CF)
            im = Image.frombytes("RGB", (w, h), p.stdout[:w * h * 3]) if len(p.stdout) >= w * h * 3 else Image.new("RGB", (w, h))
            d = ImageDraw.Draw(im)
            inside = a <= t <= b
            d.rectangle([0, 0, w - 1, h - 1], outline=(220, 40, 60) if inside else (60, 60, 60), width=3 if inside else 1)
            d.text((5, 4), f"{int(t // 3600)}:{int(t % 3600 // 60):02d}:{t % 60:05.2f}", fill=(255, 230, 0))
            tiles.append(im)
        rows = (len(tiles) + cols - 1) // cols
        band = Image.new("RGB", (cols * w, rows * h), (12, 12, 14))
        for i, im in enumerate(tiles):
            band.paste(im, ((i % cols) * w, (i // cols) * h))
        bands.append(band)
    sheet = Image.new("RGB", (cols * w, sum(b.height + 12 for b in bands)), (12, 12, 14))
    y = 0
    for b in bands:
        sheet.paste(b, (0, y))
        y += b.height + 12
    sheet.save(out, quality=80)
    return out


# ---------------------------------------------------------------- sound
def _probe(path, *args):
    r = subprocess.run(["ffprobe", "-v", "error", *args, "-of", "json", str(path)], capture_output=True, text=True,
                       encoding="utf-8", creationflags=agent.NO_CF)
    return json.loads(r.stdout or "{}")


def _audio(path):
    return _probe(path, "-select_streams", "a", "-show_entries",
                  "stream=codec_name,channels,channel_layout,sample_rate:stream_disposition").get("streams", [])


def _dolby_silenced(video, k, s, ranges, work):
    """Audio track k (AC3/E-AC3) as a raw stream with the frames touching `ranges` replaced by silent ones, every other
    byte (Atmos too) as it was -> (path, first timestamp), or None when it can't be done this way."""
    import shutil
    if s["codec_name"] not in ("ac3", "eac3"):
        return None
    pk = [(float(p["pts_time"]), int(p["size"])) for p in
          _probe(video, "-select_streams", f"a:{k}", "-show_entries", "packet=pts_time,size").get("packets", []) if "pts_time" in p]
    step = 1536 / int(s["sample_rate"])
    if not pk or any(abs(t - pk[0][0] - i * step) > 0.02 for i, (t, _) in enumerate(pk)):
        return None                                        # gaps or short frames: a raw stream would lose the timing
    sizes = [n for _, n in pk]
    es, quiet, out = (work / f"sound{k}{x}.{s['codec_name']}" for x in ("", "-quiet", "-muted"))
    rate = round(max(set(sizes), key=sizes.count) * 8 / step)
    made = [subprocess.run(["ffmpeg", "-v", "error", "-y", *args, "-f", s["codec_name"], str(path)], capture_output=True,
                           creationflags=agent.NO_CF).returncode for args, path in (
        (["-i", str(video), "-map", f"0:a:{k}", "-c", "copy"], es),
        (["-f", "lavfi", "-i", f"anullsrc=r={s['sample_rate']}:cl={s.get('channel_layout') or 'stereo'}", "-t", "0.5",
          "-c:a", s["codec_name"], "-b:a", str(rate)], quiet))]
    if any(made) or es.stat().st_size != sum(sizes):       # e.g. 7.1, which the encoder doesn't know
        return None
    q = [int(p["size"]) for p in _probe(quiet, "-show_entries", "packet=size")["packets"]]
    silent = quiet.read_bytes()[sum(q[:3]):sum(q[:4])]
    with open(es, "rb") as src, open(out, "wb") as dst:
        for t, n in pk:
            frame = src.read(n)
            # 12 ms early: a frame's sound rings on 5 ms into the next one
            dst.write(silent if any(t < b and t + step > a - 0.012 for a, b in ranges) else frame)
    es.unlink()
    return out, pk[0][0]


def mute(video, ranges, work):
    """Every audio track of `video`, silent inside `ranges` (the file's own timestamps) -> .mka, or None without audio.
    Dolby tracks keep their own data around the silence; the others are decoded and stored losslessly as FLAC, as
    there is no lossless encoder for DTS-HD and a TrueHD stream can't be cut anywhere."""
    streams = _audio(video)
    if not streams:
        return None
    on = "+".join(f"between(t,{a - 0.01:.3f},{b:.3f})" for a, b in ranges)
    inputs, maps = [], []
    for k, s in enumerate(streams):
        dolby = _dolby_silenced(video, k, s, ranges, work)
        if dolby:
            inputs += ["-itsoffset", f"{dolby[1]:.6f}", "-i", str(dolby[0])]
            maps += ["-map", f"{len(inputs) // 4}:a:0", f"-c:a:{k}", "copy"]
        else:
            fmt = "s16|s32" if s["codec_name"] in ("truehd", "mlp", "dts", "flac", "alac") or s["codec_name"].startswith("pcm") else "s16"
            maps += ["-map", f"0:a:{k}", f"-c:a:{k}", "flac", f"-filter:a:{k}",
                     f"aformat=sample_fmts={fmt},asetnsamples=n=480:p=0,volume=0:precision=fixed:enable='{on}'"]   # 10 ms steps
        maps += [f"-map_metadata:s:a:{k}", f"0:s:a:{k}", f"-disposition:a:{k}",
                 "+".join(n for n, v in s.get("disposition", {}).items() if v) or "0"]
    out = work / "sound.mka"
    r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-copyts", "-i", str(video), *inputs, *maps, "-map_chapters", "-1", str(out)],
                       capture_output=True, text=True, creationflags=agent.NO_CF)
    if r.returncode:
        raise RuntimeError("silencing the blurred scenes failed: " + r.stderr[-200:])
    for f in work.glob("sound*-*.*"):
        f.unlink()
    return out


def verify_sound(src, out, ranges):
    """Every track is still there, ends when it did, and is silent in every range (seconds from the film's start)."""
    tracks = _audio(src)
    if len(_audio(out)) != len(tracks):
        raise RuntimeError("the edited film has a different number of audio tracks")
    length = float(_probe(src, "-show_entries", "format=duration")["format"]["duration"])

    tail = ["-read_intervals", f"{length - 30}%"] if length > 60 else []     # seeking to 0 in a short file can find nothing

    def ends(path):                                        # all streams at once: a seek by one audio track can find nothing
        last = [0.0] * len(tracks)
        order = [s["index"] for s in _probe(path, "-select_streams", "a", "-show_entries", "stream=index")["streams"]]
        for p in _probe(path, *tail, "-show_entries", "packet=stream_index,pts_time").get("packets", []):
            if p["stream_index"] in order and "pts_time" in p:
                k = order.index(p["stream_index"])
                last[k] = max(last[k], float(p["pts_time"]))
        return last
    for k, (was, now) in enumerate(zip(ends(src), ends(out))):
        if abs(was - now) > 0.15:
            raise RuntimeError(f"audio track {k + 1} no longer matches the picture (ends at {now:.2f} s, not {was:.2f})")
        for a, b in ranges:
            r = subprocess.run(["ffmpeg", "-hide_banner", "-ss", f"{a + 0.05}", "-t", f"{b - a - 0.1}", "-i", str(out), "-map", f"0:a:{k}",
                                "-af", "volumedetect", "-f", "null", "-"], capture_output=True, text=True, creationflags=agent.NO_CF)
            loud = re.search(r"max_volume: (\S+) dB", r.stderr)
            if r.returncode or (loud and float(loud[1]) > -60):
                raise RuntimeError(f"audio track {k + 1} is not silent at {a:.1f}s")


# ---------------------------------------------------------------- render
def _packets(video, a, b):
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-read_intervals", f"{max(0, a)}%{b}",
                        "-show_entries", "packet=pts_time,flags", "-of", "csv=p=0", str(video)],
                       capture_output=True, text=True, creationflags=agent.NO_CF)
    out = []
    for line in r.stdout.splitlines():
        p = line.split(",")
        if len(p) >= 2 and p[0] not in ("", "N/A"):
            out.append((float(p[0]), "K" in p[1]))
    return out


def clean_keys(video, a, b):
    """Keyframes in [a, b] that no later packet reaches back across (safe to cut at)."""
    pk = _packets(video, a, b)
    keys = []
    for i, (t, k) in enumerate(pk):
        if k:
            nxt = [pt for pt, _ in pk[i + 1:i + 60]]
            prev = [pt for pt, _ in pk[max(0, i - 60):i]]
            if nxt and min(nxt) > t and (not prev or max(prev) < t):
                keys.append(t)
    return keys


def _video_info(video):
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                        "stream=codec_name,pix_fmt,width,height,r_frame_rate,color_transfer,color_primaries", "-of", "json",
                        str(video)], capture_output=True, text=True, creationflags=agent.NO_CF)
    return json.loads(r.stdout)["streams"][0]


def _start(video):
    """The file's first timestamp. ffmpeg's -ss and the scan count from it; packet times and -copyts do not."""
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=start_time", "-of", "csv=p=0", str(video)],
                       capture_output=True, text=True, creationflags=agent.NO_CF)
    try:
        return float(r.stdout.strip())
    except ValueError:                                   # "N/A"
        return 0.0


def _hdr_params(video):
    """x265 parameters that keep HDR10 (colour, mastering display, light level) as in the source."""
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-read_intervals", "%+#1", "-show_frames",
                        "-show_entries", "frame=side_data_list", "-of", "json", str(video)], capture_output=True, text=True,
                       creationflags=agent.NO_CF)
    sd = {d["side_data_type"]: d for f in json.loads(r.stdout or "{}").get("frames", []) for d in f.get("side_data_list", [])}
    md, cl = sd.get("Mastering display metadata"), sd.get("Content light level metadata")
    q = lambda v, s: round(int(str(v).split("/")[0]) * s / int(str(v).split("/")[1]))  # noqa: E731
    out = ["hdr10=1", "hdr10-opt=1", "repeat-headers=1", "colorprim=bt2020", "transfer=smpte2084", "colormatrix=bt2020nc", "range=limited"]
    if md:
        out.append("master-display=" + "".join(f"{k}({q(md[k + '_x'], 50000)},{q(md[k + '_y'], 50000)})" for k in ("green", "blue", "red"))
                   + f"WP({q(md['white_point_x'], 50000)},{q(md['white_point_y'], 50000)})"
                   + f"L({q(md['max_luminance'], 10000)},{q(md['min_luminance'], 10000)})")
    if cl:
        out.append(f"max-cll={cl['max_content']},{cl['max_average']}")
    return out


def plan(video, ranges):
    """Approved blur ranges -> re-encode spans between clean keyframes, merged when they overlap.
    -> [{"k1", "k2", "blur": [[a, b], ...]}]"""
    spans = []
    for a, b in sorted(ranges):
        keys = clean_keys(video, a - 60, b + 60)
        k1 = max([k for k in keys if k <= a - 0.1], default=None)
        k2 = min([k for k in keys if k >= b + 0.1], default=None)
        if k1 is None or k2 is None:
            raise RuntimeError(f"no clean keyframe around {a:.1f}-{b:.1f}")
        if spans and k1 <= spans[-1]["k2"] + 2.0:             # close spans become one: no sliver between them
            spans[-1]["k2"] = max(spans[-1]["k2"], k2)
            spans[-1]["blur"].append([a, b])
        else:
            spans.append({"k1": k1, "k2": k2, "blur": [[a, b]]})
    return spans


def dovi_profile(video):
    """Dolby Vision profile of the first video stream (5, 7, 8 ...), or None when it is not Dolby Vision."""
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream_side_data", "-of", "json",
                        str(video)], capture_output=True, text=True, creationflags=agent.NO_CF)
    for stream in json.loads(r.stdout or "{}").get("streams", []):
        for side in stream.get("side_data_list", []):
            if side.get("side_data_type") == "DOVI configuration record":
                return int(side.get("dv_profile", 0))
    return None


def without_dolby_vision(video, work):
    """Profile 8 keeps a full HDR10 picture under its Dolby Vision layer: a stream copy without that layer lets the
    blurred spans (re-encoded as HDR10) match the rest of the film. Other profiles have no usable HDR10 base."""
    profile = dovi_profile(video)
    if profile is None:
        return video
    if profile != 8:
        raise RuntimeError(f"Dolby Vision profile {profile} cannot be blurred without wrong colours. "
                           "Keep the scenes or cancel this title.")
    plain = Path(work) / "no-dolby-vision.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(video), "-map", "0", "-c", "copy", "-bsf:v", "dovi_rpu=strip=1",
                    str(plain)], check=True, capture_output=True, creationflags=agent.NO_CF)
    if dovi_profile(plain) is not None:
        raise RuntimeError("Could not remove the Dolby Vision layer before blurring.")
    return plain


def render(video, ranges, work, progress=None):
    """Blur and silence `ranges` in `video` -> path of the edited file in `work`; the source is only read."""
    import shutil
    work = Path(work)
    shutil.rmtree(work, ignore_errors=True)               # pieces left by a crashed attempt would break the cut count
    work.mkdir(parents=True, exist_ok=True)
    video = without_dolby_vision(video, work)
    info = _video_info(video)
    num, den = (int(x) for x in info["r_frame_rate"].split("/"))
    fps = num / den
    w, h = int(info["width"]), int(info["height"])
    hdr = info.get("color_transfer") == "smpte2084"
    ten = "10" in str(info.get("pix_fmt"))
    start = _start(video)
    spans = plan(video, [(a + start, b + start) for a, b in ranges])      # from here on: the file's own timestamps
    ts = lambda s: f"{int(s // 3600):02d}:{int(s % 3600 // 60):02d}:{s % 60:06.3f}"  # noqa: E731
    codec_es = "hevc" if info["codec_name"] == "hevc" else "h264"
    # pieces in film order: ("keep", a, b) stream copy | ("mid", n) re-encoded span | ("restore", a, b): the stretch from a
    # span's end to the next clean keyframe, re-muxed so the film's own parameter sets are sent again (the span's
    # in-band ones would otherwise stay active and break the decode of everything after it)
    pieces, cur = [], 0.0
    for n, sp in enumerate(spans):
        if sp["k1"] - cur > 0.02:
            pieces.append(("keep", cur, sp["k1"]))
        pieces.append(("mid", n))
        nxt = spans[n + 1]["k1"] if n + 1 < len(spans) else None
        # at least a second: a one-frame raw stream can't be re-wrapped (The Town, 2026-11-27)
        k3 = min([k for k in clean_keys(video, sp["k2"] + 1.0, sp["k2"] + 60) if k >= sp["k2"] + 1.0], default=None)
        if nxt is not None and (k3 is None or k3 > nxt):
            k3 = nxt
        pieces.append(("restore", sp["k2"], k3))
        cur = k3
    if cur is not None:
        pieces.append(("keep", cur, None))
    cuts_wanted = [x for x in pieces if x[0] != "mid"]
    rng = ",".join(f"{ts(x[1])}-{ts(x[2])}" if x[2] is not None else f"{ts(x[1])}-" for x in cuts_wanted)
    r = subprocess.run([agent.MKV + r"\mkvmerge.exe", "-q", "-o", str(work / "cut.mkv"), "-A", "-S", "-B", "-M", "--no-chapters",
                        "--split", f"parts:{rng}", str(video)], capture_output=True, text=True, creationflags=agent.NO_CF)
    made = sorted(work.glob("cut-*.mkv")) or ([work / "cut.mkv"] if (work / "cut.mkv").exists() else [])
    if r.returncode not in (0, 1) or len(made) != len(cuts_wanted):
        raise RuntimeError(f"could not cut the film ({len(made)} of {len(cuts_wanted)} pieces)")
    files = dict(zip(cuts_wanted, made))
    for x in cuts_wanted:
        if x[0] == "restore":
            es = work / f"restore.{codec_es}"
            r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(files[x]), "-map", "0:v:0", "-c:v", "copy",
                                "-bsf:v", f"{codec_es}_mp4toannexb", "-f", codec_es, str(es)], capture_output=True, text=True,
                               creationflags=agent.NO_CF)
            fixed = files[x].with_name(files[x].stem + "-r.mkv")
            r2 = subprocess.run([agent.MKV + r"\mkvmerge.exe", "-q", "-o", str(fixed), "--default-duration", f"0:{num}/{den}p", str(es)],
                                capture_output=True, text=True, creationflags=agent.NO_CF)
            es.unlink(missing_ok=True)
            if r.returncode or r2.returncode not in (0, 1):
                raise RuntimeError("could not restore the film's headers after an edit")
            files[x].unlink(missing_ok=True)
            files[x] = fixed
    mids = []
    for n, s in enumerate(spans):
        frames = round((s["k2"] - s["k1"]) * fps)
        enable = "+".join(f"between(t,{a},{b})" for a, b in s["blur"])
        # a fixed 16x9 whatever the resolution, then a blur scaled to the height: 1/48 still left lingerie and a body
        # outline readable on a 4K film (The Town 14:05, 2026-11-27); 16x9 leaves only soft colour
        blur = (f"[0:v]split[a][b];[b]scale=16:9,scale={w}:{h}:flags=bilinear,gblur=sigma={max(20, h // 24)}[bl];"
                f"[a][bl]overlay=enable='{enable}'[v]")
        raw = work / f"mid{n}.{'hevc' if info['codec_name'] == 'hevc' or hdr else 'h264'}"
        if info["codec_name"] == "hevc" or hdr:
            # no B-frames: the span's timestamps can't run backwards at a join; headers in-band: the film's own header
            # (kept by mkvmerge) never decodes the new frames
            params = (_hdr_params(video) if hdr else ["repeat-headers=1"]) + ["log-level=error", "aud=1", "keyint=48", "min-keyint=1", "bframes=0"]
            codec = ["-c:v", "libx265", "-preset", "slow", "-crf", "14", "-pix_fmt", "yuv420p10le" if ten else "yuv420p",
                     "-x265-params", ":".join(params), "-f", "hevc"]
        else:
            codec = ["-c:v", "libx264", "-preset", "slow", "-crf", "14", "-pix_fmt", "yuv420p", "-bf", "0",
                     "-x264-params", "repeat-headers=1:aud=1", "-f", "h264"]
        cmd = ["ffmpeg", "-v", "error", "-y", "-copyts", "-ss", f"{s['k1'] - start:.6f}", "-i", str(video), "-frames:v", str(frames),
               "-filter_complex", blur, "-map", "[v]"] + codec + [str(raw)]
        r = subprocess.run(cmd, capture_output=True, text=True, creationflags=agent.NO_CF)
        if r.returncode:
            raise RuntimeError("re-encoding a blurred shot failed: " + r.stderr[-200:])
        mid = work / f"mid{n}.mkv"
        subprocess.run([agent.MKV + r"\mkvmerge.exe", "-q", "-o", str(mid), "--default-duration", f"0:{num}/{den}p", str(raw)],
                       capture_output=True, creationflags=agent.NO_CF)
        raw.unlink(missing_ok=True)
        mids.append(mid)
        if progress:
            progress((n + 1) / len(spans) * 50)
    order = [mids[x[1]] if x[0] == "mid" else files[x] for x in pieces]
    video_only = work / "video.mkv"
    args = [agent.MKV + r"\mkvmerge.exe", "-q", "-o", str(video_only), str(order[0])]
    for p in order[1:]:
        args += ["+", str(p)]
    r = subprocess.run(args, capture_output=True, text=True, creationflags=agent.NO_CF)
    if r.returncode not in (0, 1):
        raise RuntimeError("joining the film failed: " + r.stdout[-200:])
    for p in order:
        p.unlink(missing_ok=True)
    out = work / "family.mkv"
    sound = mute(video, [(a + start, b + start) for a, b in ranges], work)
    r = subprocess.run([agent.MKV + r"\mkvmerge.exe", "-q", "-o", str(out), str(video_only)]
                       + (["--no-global-tags", str(sound), "-A"] if sound else []) + ["-D", str(video)],
                       capture_output=True, text=True, creationflags=agent.NO_CF)
    video_only.unlink(missing_ok=True)
    if sound:
        sound.unlink(missing_ok=True)
    if r.returncode not in (0, 1):
        raise RuntimeError("adding audio and subtitles failed: " + r.stdout[-200:])
    verify(video, out, [dict(s, k1=s["k1"] - start, k2=s["k2"] - start) for s in spans])      # it seeks with -ss
    verify_sound(video, out, ranges)
    return out


def _count(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_packets", "-show_entries",
                        "stream=nb_read_packets", "-of", "csv=p=0", str(path)], capture_output=True, text=True, creationflags=agent.NO_CF)
    return int(r.stdout.strip().split(",")[0] or 0)          # Dolby Vision adds an empty side-data field: "162072,"


def _md5(path, a, t):
    r = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{max(0, a)}", "-t", f"{t}", "-i", str(path), "-map", "0:v:0",
                        "-f", "framemd5", "-"], capture_output=True, text=True, creationflags=agent.NO_CF)
    return [line.split(",")[-1].strip() for line in r.stdout.splitlines() if line and not line.startswith("#")]


def verify(src, out, spans):
    """Same number of frames; every join decodes cleanly; frames just outside each span are bit-identical."""
    if _count(src) != _count(out):
        raise RuntimeError("the edited film has a different number of frames")
    for n, s in enumerate(spans):
        r = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{max(0, s['k1'] - 6)}", "-t", f"{s['k2'] - s['k1'] + 12}",
                            "-i", str(out), "-map", "0:v:0", "-f", "null", "-"], capture_output=True, text=True, creationflags=agent.NO_CF)
        if r.stderr.strip():
            raise RuntimeError("decode error at a join: " + r.stderr[-200:])
        # the untouched frames on each side, never reaching into a neighbouring edit (The Town: two edits 2.3 s apart)
        prev_end = spans[n - 1]["k2"] if n else 0.0
        next_start = spans[n + 1]["k1"] if n + 1 < len(spans) else None
        for a, b in ((max(prev_end + 0.2, s["k1"] - 4), s["k1"] - 0.2),
                     (s["k2"] + 0.2, min(s["k2"] + 3.5, next_start - 0.2) if next_start is not None else s["k2"] + 3.5)):
            if b - a < 0.3:
                continue                                   # no untouched stretch here (edits back to back)
            # by frame sequence, not by time: re-wrapped pieces round timestamps to the millisecond, which can move a
            # seek by one frame; the original frames must appear unchanged and in order in a slightly wider window
            x, y = _md5(src, a, b - a), _md5(out, a - 0.5, b - a + 1)
            if not x or not any(y[i:i + len(x)] == x for i in range(len(y) - len(x) + 1)):
                raise RuntimeError(f"frames changed outside the edit near {a:.1f}s")


# ---------------------------------------------------------------- the queue step
def audit(folder, video, progress=None):
    """Scan a prepared title and write review.json with candidate scenes (and their frame strips). -> scenes."""
    folder = Path(folder)
    rows = score(video, progress)
    (folder / "family-scores.json").write_text(json.dumps(rows), encoding="utf-8")
    widened = []
    for s in scenes(rows):
        a, b = shot_range(video, s["from"], s["to"])
        if widened and a <= widened[-1]["to"]:                 # two scenes in one shot: one review entry
            widened[-1].update(to=max(widened[-1]["to"], b), kinds=sorted(set(widened[-1]["kinds"]) | set(s["kinds"])),
                               peak=max(widened[-1]["peak"], s["peak"]), seen_to=s["to"])
        else:
            widened.append(dict(s, **{"from": a, "to": b, "seen_from": s["from"], "seen_to": s["to"]}))
    found = []
    for n, s in enumerate(widened):
        shot = folder / f"scene{n}.jpg"
        # the strip shows the flagged moments (so the reason is visible); the blur still covers the whole shot
        strip(video, max(s["from"], s["seen_from"] - 0.5), min(s["to"], s["seen_to"] + 0.5), shot)
        found.append({"id": n, "from": s["from"], "to": s["to"], "kinds": s["kinds"], "peak": round(float(s["peak"]), 3),
                      "decision": None, "image": shot.name})
    review = {"created": time.time(), "scenes": found, "added": [], "stage": "review"}
    (folder / "review.json").write_text(json.dumps(review, ensure_ascii=False, indent=1), encoding="utf-8")
    return found
