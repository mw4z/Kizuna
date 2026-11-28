"""Add the styled subtitle track (in the subtitle language) as the default subtitle, in place (via .tmp + verify)."""
import json
import os
import subprocess
import sys

import language

MKV = r"C:\Program Files\MKVToolNix"
HERE = os.path.dirname(os.path.abspath(__file__))


def info(p):
    return json.loads(subprocess.run([MKV + r"\mkvmerge.exe", "-J", p], capture_output=True,
                                     text=True, encoding="utf-8",
                                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout)


def bars(video, height, seconds, samples=7):
    """(top, bottom) black bars encoded into the picture, as fractions of the frame height: the median of ffmpeg's
    cropdetect at `samples` points (near-black scenes ignored). limit=0.1 is relative, so 10-bit HDR black counts."""
    import re
    import statistics
    found = []
    for k in range(1, samples + 1):
        r = subprocess.run(["ffmpeg", "-hide_banner", "-ss", f"{seconds * k / (samples + 1):.1f}", "-i", video, "-t", "1",
                            "-map", "0:v:0", "-vf", "cropdetect=limit=0.1:round=2:reset=0", "-f", "null", "-"],
                           capture_output=True, text=True, errors="replace", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        m = re.findall(r"crop=\d+:(\d+):\d+:(\d+)", r.stderr)
        if m and int(m[-1][0]) >= height * 0.4:
            h, y = int(m[-1][0]), int(m[-1][1])
            found.append((y, height - y - h))
    if not found:
        return 0.0, 0.0
    top, bottom = statistics.median_low(found)
    return max(0, top) / height, max(0, bottom) / height


def inside_picture(ass, top, bottom):
    """Raise the subtitle style margins by the letterbox bars so the text sits on the picture, not in a black bar
    that a TV's zoom/aspect setting crops away (Baby Driver, The Town: 2.39:1 inside a 16:9 frame)."""
    t = open(ass, encoding="utf-8-sig").read()
    if "; Kizuna: inside picture" in t or not (top or bottom):
        return False
    import re
    ry = float((re.search(r"^PlayResY:\s*([\d.]+)", t, re.M) or [0, 288])[1])

    def lift(m):
        f = m.group(1).split(",")
        if len(f) == 23:                                   # Name ... Alignment(18), MarginL, MarginR, MarginV(21), Encoding
            an = int(f[18])
            bar = bottom if an in (1, 2, 3) else top if an in (7, 8, 9) else 0
            f[21] = str(int(f[21]) + round(bar * ry))
        return "Style: " + ",".join(f)
    t = re.sub(r"^Style: (.*)$", lift, t, flags=re.M)
    t = t.replace("[Script Info]", "[Script Info]\n; Kizuna: inside picture", 1)
    open(ass, "w", encoding="utf-8-sig", newline="\n").write(t)
    return True


class Locked(PermissionError):
    """The new file is built and fully verified (`tmp`), only the swap over the original was refused."""
    def __init__(self, tmp):
        super().__init__(f"episode in use; verified output waiting at {tmp}")
        self.tmp = tmp


class VerifyFailed(RuntimeError):
    pass


def mux(video, ass, progress=None, check=None):
    """check(tmp) -> bool: extra verification of the built file; the original is only replaced when it passes."""
    src = info(video)
    tr = src["tracks"]
    vid = next((t for t in tr if t["type"] == "video"), None)
    try:                                                    # placement only: never the reason a mux fails
        height = int(vid["properties"]["pixel_dimensions"].split("x")[1])
        inside_picture(ass, *bars(video, height, src["container"]["properties"]["duration"] / 1e9))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    old = [t["id"] for t in tr if t["type"] == "subtitles" and language.is_own(t["properties"].get("track_name"))]
    tr = [t for t in tr if t["id"] not in old]             # replace our earlier track, if any
    subs = [t for t in tr if t["type"] == "subtitles"]
    have = {a["file_name"] for a in src.get("attachments", [])}
    tmp = video[:-4] + ".tmp.mkv"
    cmd = [MKV + r"\mkvmerge.exe", "--gui-mode", "-o", tmp]
    for t in subs:
        cmd += ["--default-track-flag", f"{t['id']}:no"]
    if old:
        cmd += ["--subtitle-tracks", ",".join(str(t["id"]) for t in subs)] if subs else ["--no-subtitles"]
    cmd += [video, "--language", f"0:{language.iso2()}", "--track-name", f"0:{language.own_name()}",
            "--default-track-flag", "0:yes", "--sub-charset", "0:UTF-8", ass]
    import subtitle_style
    for f in subtitle_style.font_files(ass):              # the font the style uses, so every player draws it
        if os.path.basename(f) not in have:
            cmd += ["--attachment-mime-type", "application/x-truetype-font", "--attach-file", f]
    first_sub = min((t["id"] for t in subs), default=10**9)   # no subtitles at all: Arabic goes last (audit #7)
    order = [f"0:{t['id']}" for t in tr if t["id"] < first_sub] + ["1:0"] + \
            [f"0:{t['id']}" for t in tr if t["id"] >= first_sub]
    cmd += ["--track-order", ",".join(order)]
    pr = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    out = []
    for ln in pr.stdout:
        out.append(ln)
        if progress and ln.startswith("#GUI#progress "):
            progress(float(ln.split()[1].rstrip("%")))
    if pr.wait() not in (0, 1):
        if os.path.exists(tmp):
            os.remove(tmp)                                   # never leave a half-written .tmp next to the episode
        raise RuntimeError("".join(out)[-800:])
    new = info(tmp)
    nt = new["tracks"]
    ara = [t for t in nt if t["type"] == "subtitles" and t["properties"].get("track_name") == language.own_name()]
    defs = [t for t in nt if t["type"] == "subtitles" and t["properties"].get("default_track")]
    ok = (len(nt) == len(tr) + 1 and len(ara) == 1 and defs == ara
          and abs(new["container"]["properties"]["duration"] - src["container"]["properties"]["duration"]) < 5e8)
    if not ok or (check and not check(tmp)):
        os.remove(tmp)
        raise VerifyFailed("verification failed, original untouched")
    try:
        os.replace(tmp, video)
    except PermissionError as e:
        raise Locked(tmp) from e
    return f"ok: {len(nt)} tracks, {language.name()} = track {ara[0]['id']} (only default subtitle)"


if __name__ == "__main__":
    for pair in sys.argv[1:]:
        v, a = pair.split("|")
        print(os.path.basename(v)[:50], "->", mux(v, a), flush=True)
