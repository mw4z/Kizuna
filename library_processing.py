"""Durable mandatory subtitle processing (in the subtitle language) for Stremio and manually added library files."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time

import agent
import language

FILE = Path(agent.HERE) / "library-processing.json"
ROOT = Path(agent.WORK) / "library-processing"
_guard = threading.RLock()
_processor = threading.Lock()
_family_busy = threading.Lock()         # the family thread: never the subtitle queue's lock, so it keeps flowing


def _family_job(key):
    try:
        with _guard:
            record = read().get(key)
        if record and record["status"] == "family":
            process_record(key, record)
    except Exception as error:
        agent.log(f"Family audit thread: {type(error).__name__}: {str(error)[:160]}")
    finally:
        _family_busy.release()
MEDIA = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".webm"}


def read():
    if not FILE.exists():
        return {}
    return json.loads(FILE.read_text(encoding="utf-8"))


def save_record(key, record):
    with _guard:
        data = read()
        old = data.get(key, {})
        if old.get("status") == "cancelled" and record.get("status") != "cancelled" \
                and record.get("input_signature") == old.get("input_signature"):
            return                                   # cancelled by the user: a worker finishing late can't revive it
                                                     # (a new download of the episode has a new signature and may)
        record["updated"] = time.time()
        data[key] = record
        agent.write_atomic(FILE, json.dumps(data, ensure_ascii=False))


def signature(path):
    info = Path(path).stat()
    return [info.st_size, info.st_mtime_ns]


STYLED = ("S_TEXT/ASS", "S_TEXT/SSA")


def styled_target(path):
    """True when the file already carries a styled (ASS/SSA) subtitle in the subtitle language, whatever its name.

    Hand-made fansub tracks (e.g. Bleach's "العربية [Kurai Mangetsu]") are already house quality; rebuilding
    them in the plain weekly style flattened their styles, lyrics and signs (2026-11-15, Bleach 196-201)."""
    try:
        tracks = agent.tracks(str(path))
    except Exception:
        return False
    return any(t.get("type") == "subtitles"
               and language.is_code(t.get("properties", {}).get("language", ""))
               and str(t.get("properties", {}).get("codec_id", "")).upper() in STYLED
               for t in tracks)


def unchanged_reason(path):
    """Why a library file needs no subtitle work (styled subtitles or a dub in the subtitle language), else None. Checked
    before any copy: most queued library files are dubs, and each used to be copied twice just to find out."""
    if styled_target(path):
        return "Styled subtitles in your language already present; original unchanged"
    try:
        if agent.has_target_audio(agent.tracks(str(path))):
            return "Dub in your subtitle language already present; original unchanged"
    except Exception:
        pass
    return None


def leave_unchanged(key, path, destination, record=None, stage="Styled subtitles in your language already present; original unchanged"):
    """Record a library file that needs nothing as done, without copying or touching it."""
    record = dict(record or {}, source=str(path), destination=str(destination), manual=True,
                  metadata=(record or {}).get("metadata") or metadata_for(destination),
                  input_signature=signature(path), status="done", pct=100,
                  stage=stage, completed_signature=signature(destination))
    record.pop("retry_at", None)
    save_record(key, record)
    return record


def key_for(path):
    return hashlib.sha256(os.path.normcase(str(Path(path).resolve())).encode("utf-8")).hexdigest()


def metadata_for(path):
    path = Path(path)
    name, episode = agent.parse_name(path.name)
    if not episode and re.fullmatch(r"Season \d+", path.parent.name, re.I):
        number = re.match(r"(?:E|Episode[ ._-]*)?(\d+)(?:\D|$)", path.stem, re.I)
        if number:
            name = path.parent.parent.name
            episode = f"S{int(re.search(r'\d+', path.parent.name).group()):02d}E{int(number[1]):02d}"
    if episode:
        season, number = map(int, re.findall(r"\d+", episode))
        year = re.search(r"\b(?:19|20)\d{2}\b", name)
        return {"type": "series", "season": season, "episode": number,
                "meta": {"name": re.sub(r"\s*\(\d{4}\)", "", name).replace(".", " ").strip(),
                         "releaseInfo": year.group() if year else ""}}
    return {"type": "movie", "meta": movie_name(path.stem)}


def movie_name(stem):
    """'Dune.Part.Two.2024.1080p.WEB-DL' -> Dune Part Two / 2024; 'Blade Runner 2049 (2017)' -> Blade Runner 2049 /
    2017; '1917 (2019)' -> 1917 / 2019. A bracketed year wins; otherwise the LAST year-like number that isn't the
    whole title, so numbers inside titles survive."""
    name = re.sub(r"[._]+", " ", stem)
    name = re.sub(r"[ -]+(?:\d{3,4}p|WEB[- ]?(?:DL|Rip)|BluRay|BDRip|HDTV|x26[45]|HEVC)\b.*$", "", name, flags=re.I).strip()
    year = re.search(r"[(\[]((?:19|20)\d{2})[)\]]", name)
    if not year:
        year = ([m for m in re.finditer(r"\b((?:19|20)\d{2})\b", name) if m.start() > 0] or [None])[-1]
    if not year:
        return {"name": name, "releaseInfo": ""}
    return {"name": name[:year.start()].strip(" -([") or name, "releaseInfo": year.group(1)}


def decode_subtitle(data):
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1256", errors="replace")


def sidecar(path, folder):
    for code in (*language.info()["codes"], language.name()):
        for suffix in ("srt", "ass", "vtt"):
            candidate = Path(path).with_suffix(f".{code}.{suffix}")
            if not candidate.exists():
                continue
            target = folder / "arabic.srt"     # the worker's fixed name for the chosen subtitle (any language)
            if suffix == "srt":                 # hand-made SRTs are often in a legacy code page: store as UTF-8
                target.write_text(decode_subtitle(candidate.read_bytes()), encoding="utf-8", newline="")
            else:
                subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-y", "-i", str(candidate), "-c:s", "srt", str(target)],
                               check=True, capture_output=True, timeout=60, creationflags=agent.NO_CF)
            return


def submit(path, destination, metadata=None, progress=None, manual=False):
    path, destination = Path(path), Path(destination)
    key = key_for(destination)
    with _processor:
        with _guard:
            record = read().get(key)
        if record and record["status"] == "done" and destination.exists() and record.get("completed_signature") == signature(destination):
            return record
        reason = manual and path == destination and unchanged_reason(path)
        if reason:
            return leave_unchanged(key, path, destination, record, reason)
        if not record or record.get("status") in ("done", "cancelled") or (manual and record.get("input_signature") != signature(path)):
            folder = ROOT / key
            folder.mkdir(parents=True, exist_ok=True)
            for name in ("raw.media", "media.mkv", "arabic.srt", "ar.srt", "ar.ass", "state.json", "result.json", "progress.json"):
                (folder / name).unlink(missing_ok=True)
            record = {"source": str(path), "destination": str(destination), "metadata": metadata or metadata_for(destination),
                      "manual": manual, "input_signature": signature(path), "status": "pending",
                      "stage": "Waiting for subtitle preparation", "pct": 0}
            record["backup"] = f"original.{record['input_signature'][0]}.{record['input_signature'][1]}{path.suffix}"
            save_record(key, record)
            if shutil.disk_usage(folder).free < path.stat().st_size * (3.2 if manual else 2.2) + 500e6:
                record.update(status="waiting", stage="Not enough disk space for subtitle preparation; original retained", retry_at=time.time() + 1200)
                save_record(key, record)
                return record
            sidecar(path, folder)
            if manual:
                shutil.copy2(path, folder / "raw.media")
            else:
                shutil.move(str(path), str(folder / "raw.media"))
            save_record(key, record)
        return process_record(key, record, progress)


def process_record(key, record, progress=None):
    folder = ROOT / key
    destination = Path(record["destination"])
    if record.get("published_signature") and destination.exists() and signature(destination) == record["published_signature"]:
        # already in the library (a crash between publishing and saving "done"), also for a released family title
        record.update(status="done", stage="Subtitles verified and saved to Jellyfin", pct=100, completed_signature=signature(destination))
        save_record(key, record)
        return record
    if record["status"] == "family":                      # held for the family audit: driven by family_step
        return family_step(key, record)
    import psutil
    try:
        pid = int((folder / "worker.pid").read_text(encoding="ascii"))
        arguments = psutil.Process(pid).cmdline()
        if any(Path(arg).name == "processing_worker.py" for arg in arguments) and str(folder) in arguments:
            record.update(status="waiting", stage="Previous subtitle worker is still finishing; recovery will retry automatically", retry_at=time.time() + 30)
            save_record(key, record)
            return record
    except (OSError, ValueError, psutil.Error):
        pass
    source = Path(record["source"])
    reason = record["manual"] and source == destination and source.exists() and unchanged_reason(source)
    if reason:
        for name in ("raw.media", "media.mkv"):                 # queued before this guard existed
            (folder / name).unlink(missing_ok=True)
        return leave_unchanged(key, source, destination, record, reason)
    record.update(status="running", stage="Preparing subtitles and checking timing", pct=0)
    save_record(key, record)
    (folder / "metadata.json").write_text(json.dumps(dict(record["metadata"], _backup=record["backup"]), ensure_ascii=False), encoding="utf-8")
    (folder / "result.json").unlink(missing_ok=True)
    try:
        if not (folder / "raw.media").exists() and not (folder / record["backup"]).exists():
            original = Path(record["source"])
            if shutil.disk_usage(folder).free < original.stat().st_size * (3.2 if record["manual"] else 2.2) + 500e6:
                raise OSError("Not enough disk space")
            if record["manual"]:
                shutil.copy2(original, folder / "raw.media")
            else:
                shutil.move(str(original), str(folder / "raw.media"))
        sidecar(record["source"] if record["manual"] else record["destination"], folder)
        with subprocess.Popen([sys.executable, str(Path(agent.HERE) / "processing_worker.py"), str(folder)],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=agent.NO_CF) as process:
            started = time.monotonic()
            try:
                while process.poll() is None:
                    if time.monotonic() - started > 3 * 3600:
                        raise TimeoutError("Subtitle processing exceeded three hours")
                    try:
                        current = json.loads((folder / "progress.json").read_text(encoding="utf-8"))
                        record.update(stage=current["stage"], pct=current["pct"])
                    except (OSError, ValueError, KeyError):
                        pass
                    save_record(key, record)
                    if progress:
                        progress(record["stage"], record["pct"])
                    time.sleep(1)
            finally:
                if process.poll() is None:
                    import psutil
                    try:
                        for child in psutil.Process(process.pid).children(recursive=True):
                            try:
                                child.kill()
                            except psutil.NoSuchProcess:
                                pass
                    finally:
                        process.kill()
                        process.wait()
            if process.returncode:
                raise RuntimeError("Subtitle worker stopped unexpectedly")
        result = json.loads((folder / "result.json").read_text(encoding="utf-8"))
        held = result.get("ready") or (result.get("leave_unchanged") and (folder / "raw.media").exists())
        if held and record["metadata"].get("family") and not record.get("family_released"):
            # family audit chosen at download: never published until the user has reviewed every scene
            record.update(status="family", stage="Family audit: looking for scenes to review", pct=0, retry_at=0,
                          family={"phase": "scan", "result": result, "source": "media.mkv" if result.get("ready") else "raw.media"})
            save_record(key, record)
            return record             # the poll runs the hours-long scan, not this download's thread (it holds the locks)
        finish(key, record, folder, result)
    except Exception as error:
        record.update(status="waiting", stage="Subtitle preparation or delivery failed; original retained. Automatic retry scheduled.",
                      retry_at=backoff(record, 1200))
        agent.log(f"Library processing: {destination.name}: {type(error).__name__}")
    save_record(key, record)
    return record


def finish(key, record, folder, result):
    """Deliver a prepared title (after the family audit, when one was chosen)."""
    destination = Path(record["destination"])
    if result.get("leave_unchanged"):          # e.g. subtitles burned into the picture: nothing to add
        if not record["manual"] and not destination.exists():   # Stremio download still in raw.media: deliver as is
            # (a manual file the user deleted meanwhile must never come back)
            deliver(key, record, folder / "raw.media", destination)
        record.update(status="done", stage=result["stage"], pct=100, completed_signature=signature(destination))
        record.pop("attempts", None)
        for name in ("raw.media", "media.mkv"):
            (folder / name).unlink(missing_ok=True)
    elif not result.get("ready"):
        record.update(status="waiting", stage=result["stage"], retry_at=backoff(record, 3600))
    else:
        publish(key, record, folder)
        record.pop("attempts", None)


# ---------------------------------------------------------------- family audit (family.py does the work)
FAMILY_STAGE = {"scan": "Family audit: looking for scenes to review", "review": "Family audit: waiting for your review",
                "render": "Family audit: blurring the scenes you chose", "proof": "Family audit: check the edited scenes",
                "release": "Family audit approved: adding to the library"}


def _family_worker_alive(folder):
    import psutil
    try:
        arguments = psutil.Process(int((folder / "family-worker.pid").read_text(encoding="ascii"))).cmdline()
        return any(Path(a).name == "family_worker.py" for a in arguments) and str(folder) in arguments
    except (OSError, ValueError, psutil.Error):
        return False


def _kill_tree(process):
    import psutil
    try:
        for child in psutil.Process(process.pid).children(recursive=True):
            try:
                child.kill()
            except psutil.NoSuchProcess:
                pass
    except psutil.Error:
        pass
    process.kill()
    process.wait()


def family_step(key, record):
    """Run the next automatic step of a held title: scan, render (+proof), or release after approval."""
    folder, fam = ROOT / key, record["family"]
    phase = fam["phase"]
    if phase in ("review", "proof"):                       # waiting for the user
        return record
    try:
        if phase == "release":
            edited = folder / "family-work" / "family.mkv"
            if edited.exists():
                os.replace(edited, folder / fam["source"])
            shutil.rmtree(folder / "family-work", ignore_errors=True)
            record["family_released"] = True
            finish(key, record, folder, fam["result"])
            save_record(key, record)
            return record
        if _family_worker_alive(folder):                 # survived a watcher restart: never a second one on this folder
            record.update(retry_at=time.time() + 60)
            save_record(key, record)
            return record
        record.update(stage=FAMILY_STAGE[phase], pct=0)
        save_record(key, record)
        (folder / "family-result.json").unlink(missing_ok=True)
        with subprocess.Popen([sys.executable, str(Path(agent.HERE) / "family_worker.py"), str(folder), phase, fam["source"]],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=agent.NO_CF) as process:
            try:
                code = process.wait(timeout=6 * 3600)
            except subprocess.TimeoutExpired:
                _kill_tree(process)                          # ffmpeg/x265 children too, not just the Python worker
                raise TimeoutError("the family worker ran longer than 6 hours") from None
        out = json.loads((folder / "family-result.json").read_text(encoding="utf-8")) if (folder / "family-result.json").exists() else {}
        if code or not out.get("ok"):
            raise RuntimeError(out.get("error") or "family worker failed")
        fam["phase"] = "review" if phase == "scan" else "proof"
        fam.pop("error", None)
        record.update(stage=FAMILY_STAGE[fam["phase"]], pct=100, retry_at=None)
        record.pop("attempts", None)
    except Exception as error:
        agent.log(f"Family audit: {Path(record['destination']).name}: {type(error).__name__}: {str(error)[:160]}")
        if phase == "render":                            # a scene list that cannot be rendered: back to the user
            fam.update(phase="review", error=str(error)[:300])
            record.update(stage="Family audit: the edit failed; check the scenes and apply again. Not added to the library.",
                          retry_at=None)
        else:
            record.update(stage=f"Family audit failed ({type(error).__name__}); retrying automatically. Not added to the library.",
                          retry_at=backoff(record, 1800))
    save_record(key, record)
    return record


def _family(key, phases):
    with _guard:
        record = read().get(key)
    if not record or record["status"] != "family" or record["family"]["phase"] not in phases:
        import stremio
        raise stremio.UserError("This title is not waiting for a family review.")
    return record


def family_review(key):
    record = _family(key, ("scan", "review", "render", "proof", "release"))
    folder = ROOT / key
    review = json.loads((folder / "review.json").read_text(encoding="utf-8")) if (folder / "review.json").exists() else {"scenes": [], "added": []}
    return {"key": key, "name": Path(record["destination"]).stem, "phase": record["family"]["phase"], "stage": record["stage"],
            "scenes": review["scenes"], "added": review["added"], "proof": (folder / "proof.jpg").exists(),
            "error": record["family"].get("error", "")}


def _save_review(key, change):
    import stremio
    with _guard:
        _family(key, ("review",))
        path = ROOT / key / "review.json"
        review = json.loads(path.read_text(encoding="utf-8"))
        change(review, stremio.UserError)
        agent.write_atomic(path, json.dumps(review, ensure_ascii=False, indent=1))
    return family_review(key)


def family_decide(key, scene, decision):
    if decision not in ("blur", "keep"):
        import stremio
        raise stremio.UserError("Choose Blur or Keep.")

    def change(review, error):
        hit = [s for s in review["scenes"] if str(s["id"]) == str(scene)]
        if not hit:
            raise error("That scene is no longer listed.")
        hit[0]["decision"] = decision
    return _save_review(key, change)


def _duration(video):
    """Length in seconds (None when ffprobe cannot tell)."""
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(video)],
                       capture_output=True, text=True, creationflags=agent.NO_CF)
    try:
        return float(r.stdout.strip())
    except ValueError:
        return None


def family_add(key, start, end):
    """A scene the scan missed, by time (seconds); it is blurred from the cut before it to the cut after it."""
    try:
        a, b = float(start), float(end)
    except (TypeError, ValueError):
        a = b = -1
    length = _duration(ROOT / key / _family(key, ("review",))["family"]["source"])

    def change(review, error):
        if not 0 <= a < b or b - a > 900 or (length and b > length):   # past the end it could never be rendered
            raise error("Enter a start and end time inside the film (at most 15 minutes apart).")
        review["added"].append({"from": round(a, 2), "to": round(b, 2)})
    return _save_review(key, change)


def family_remove_added(key, index):
    def change(review, error):
        try:
            review["added"].pop(int(index))
        except (ValueError, IndexError):
            raise error("That added scene is no longer listed.")
    return _save_review(key, change)


def family_apply(key):
    """All scenes decided -> blur them (or release unchanged when nothing is to be blurred)."""
    import stremio
    with _guard:
        record = _family(key, ("review",))
        review = json.loads((ROOT / key / "review.json").read_text(encoding="utf-8"))
        if any(s["decision"] is None for s in review["scenes"]):
            raise stremio.UserError("Decide Blur or Keep for every scene first.")
        blur = [s for s in review["scenes"] if s["decision"] == "blur"] + review["added"]
        record["family"]["phase"] = "render" if blur else "release"
        record.update(stage=FAMILY_STAGE[record["family"]["phase"]], retry_at=0)
        save_record(key, record)
    return family_review(key)


def family_approve(key):
    with _guard:
        record = _family(key, ("proof",))
        record["family"]["phase"] = "release"
        record.update(stage=FAMILY_STAGE["release"], retry_at=0)
        save_record(key, record)
    return family_review(key)


def family_back(key):
    """Reject the edit: back to the scene list; the edited file and its proof are discarded."""
    with _guard:
        record = _family(key, ("proof",))
        shutil.rmtree(ROOT / key / "family-work", ignore_errors=True)
        (ROOT / key / "proof.jpg").unlink(missing_ok=True)
        record["family"]["phase"] = "review"
        record.update(stage=FAMILY_STAGE["review"], retry_at=None)
        save_record(key, record)
    return family_review(key)


def backoff(record, base):
    """Next retry time: base, 2x, 4x ... capped at a day. Every retry repeats the full copy, OCR, add-on downloads
    and audio checks, so a job that keeps failing must not do that hourly forever. A new input starts at zero."""
    record["attempts"] = record.get("attempts", 0) + 1
    return time.time() + min(86400, base * 2 ** (record["attempts"] - 1))


def deliver(key, record, source, destination):
    """Copy `source` into the library via a .part file and an atomic rename; the source stays until it's there."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    part = destination.with_name(destination.name + ".animefya.part")
    shutil.copy2(source, part)
    record.update(published_signature=signature(part))
    save_record(key, record)
    os.rename(part, destination)


def publish(key, record, folder):
    destination = Path(record["destination"])
    original = Path(record["source"])
    prepared = folder / "media.mkv"
    tracks = agent.tracks(str(prepared))
    dubbed = agent.has_target_audio(tracks)
    if not dubbed and not any(t.get("type") == "subtitles" and t.get("properties", {}).get("track_name") == language.own_name()
                              and language.is_code(t.get("properties", {}).get("language")) for t in tracks):
        raise RuntimeError("The subtitle track Kizuna adds is missing")
    if record["manual"] and signature(original) != record["input_signature"]:
        raise RuntimeError("Original changed during processing")
    if record["manual"] and dubbed:
        record.update(status="done", stage="Dub in your subtitle language already present; original unchanged", pct=100,
                      completed_signature=signature(original))
        for name in ("raw.media", "media.mkv"):
            (folder / name).unlink(missing_ok=True)
        return
    if record["manual"] and not dubbed and destination.suffix.lower() != ".mkv":
        destination = destination.with_suffix(".mkv")
    if destination.exists() and not (record["manual"] and destination == original):
        raise FileExistsError("Destination already exists")
    destination.parent.mkdir(parents=True, exist_ok=True)
    part = destination.with_name(destination.name + ".animefya.part")
    if record["manual"] and not (folder / record["backup"]).exists():
        os.replace(folder / "raw.media", folder / record["backup"])
    shutil.copy2(prepared, part)
    if record["manual"] and signature(original) != record["input_signature"]:
        part.unlink(missing_ok=True)
        raise RuntimeError("Original changed before publication")
    record.update(destination=str(destination), published_signature=signature(part))
    save_record(key, record)
    if record["manual"] and destination == original:
        os.replace(part, destination)
    else:
        os.rename(part, destination)
    if record["manual"] and destination != original:
        # The byte-exact original is retained outside Jellyfin before removing its old library entry.
        try:
            original.unlink()
        except PermissionError:
            agent.log(f"Library processing: original still in use; retrying retirement for {original.name}")
    record.update(status="done", stage="Dub preserved" if dubbed else "Subtitles and timing verified", pct=100)
    record["completed_signature"] = signature(destination)
    alert = "Kizuna: movie ready" if record["metadata"].get("type") == "movie" else "Kizuna: ready"
    try:
        agent.notify(alert, f"{destination.stem}: subtitles ready.")
    except Exception:
        agent.log("Library processing complete; notification unavailable")
    for name in ("raw.media", "media.mkv"):
        (folder / name).unlink(missing_ok=True)


def status():
    with _guard:
        return [dict(record, key=key) for key, record in read().items()]


def cancel(key):
    """The user cancels a waiting entry: it's marked cancelled (so the library scan never queues that file again),
    and the copy in Kizuna's work folder is deleted. A file the user placed in a library is never touched; a Stremio
    download that was waiting is removed with the work folder. An entry being prepared right now can't be cancelled."""
    import stremio
    with _guard:
        record = read().get(key)
        if not record or record["status"] in ("done", "cancelled"):
            raise stremio.UserError("That episode is no longer waiting.")
        if record["status"] == "running" or (record["status"] == "family" and _family_worker_alive(ROOT / key)):
            raise stremio.UserError("It is being prepared right now. Try again when it finishes.")
        record.update(status="cancelled", stage="Cancelled", retry_at=None)
        save_record(key, record)
    shutil.rmtree(ROOT / key, ignore_errors=True)
    agent.log(f"library: cancelled {Path(record['destination']).name}")
    return {"cancelled": key}


def retry(key):
    """The user asks for a waiting entry to be checked now instead of at its backed-off time (the attempt count,
    and so the next backoff, is kept)."""
    import stremio
    with _guard:
        record = read().get(key)
        family_step_due = record and record["status"] == "family" and record["family"]["phase"] in ("scan", "render", "release")
        if not record or (record["status"] not in ("waiting", "pending") and not family_step_due):
            raise stremio.UserError("That episode is not waiting for a check.")
        record["retry_at"] = 0
        save_record(key, record)
    agent.log(f"library: check now {Path(record['destination']).name}")
    return {"retried": key}


def poll(observed):
    import stremio
    with _guard:
        records = read()
    for key, record in records.items():
        if record["status"] == "done" and record["manual"] and record["source"] != record["destination"]:
            original = Path(record["source"])
            destination = Path(record["destination"])
            if original.exists() and signature(original) == record["input_signature"] and destination.exists() and signature(destination) == record.get("completed_signature"):
                try:
                    original.unlink()
                except PermissionError:
                    pass
        held = record["status"] == "family" and record["family"]["phase"] in ("review", "proof")
        if record["status"] not in ("done", "cancelled") and not held and (record.get("retry_at") or 0) <= time.time():
            if record["status"] == "family":               # hours of scan/render: own thread, one at a time (one GPU)
                if _family_busy.acquire(blocking=False):
                    threading.Thread(target=_family_job, args=(key,), daemon=True, name="family").start()
                continue
            if not _processor.acquire(blocking=False):
                continue
            try:
                with _guard:
                    record = read().get(key, record)
                if record["status"] not in ("done", "cancelled"):
                    process_record(key, record)
            except (OSError, ValueError, KeyError):
                record.update(status="waiting", stage="Processing queue entry needs attention; original retained", retry_at=backoff(record, 1200))
                save_record(key, record)
            finally:
                _processor.release()
    with _guard:
        records = read()
    completed = {r["destination"]: r for r in records.values() if r["status"] == "done"}
    for library in stremio.libraries():
        for path in Path(library["path"]).rglob("*"):
            if path.suffix.lower() not in MEDIA or ".tmp." in path.name or not path.is_file():
                continue
            stamp = signature(path)
            key = key_for(path)
            record = records.get(key)
            if completed.get(str(path), {}).get("completed_signature") == stamp:
                continue
            if record and record["status"] == "done" and record["source"] != record["destination"] and record["input_signature"] == stamp:
                continue
            if record and record["status"] != "done" and (not record["manual"] or record.get("input_signature") == stamp):
                continue
            # Do not redo a verified copy of the weekly inbox, but raw manual copies still need preparation.
            inbox = Path(agent.FOLDER) / path.name
            if Path(library["path"]).resolve() == Path(agent.LIBRARY).resolve() and inbox.exists() and signature(inbox) == stamp:
                tracks = agent.tracks(str(path))
                if agent.has_target_audio(tracks) or any(t.get("type") == "subtitles" and language.is_own(t.get("properties", {}).get("track_name")) for t in tracks):
                    continue
            prior = observed.get(str(path))
            observed[str(path)] = (stamp, prior[1] if prior and prior[0] == stamp else time.time())
            if time.time() - observed[str(path)][1] >= 60:
                submit(path, path, manual=True)
    return {path: value for path, value in observed.items() if Path(path).exists()}


def watch():
    observed = {}
    while True:
        try:
            observed = poll(observed)
        except Exception as error:
            agent.log(f"Library processing queue: {type(error).__name__}")
        time.sleep(30)
