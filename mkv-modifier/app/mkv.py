"""Reading and changing Matroska track headers with the MKVToolNix command line tools."""
import json
import os
import shutil
import subprocess
import uuid

# What the editor may change, per track type: field -> (mkvpropedit property, mkvmerge JSON property)
FIELDS = {
    "audio": {
        "language": ("language", None),
        "name": ("name", "track_name"),
        "original": ("flag-original", "flag_original"),
        "commentary": ("flag-commentary", "flag_commentary"),
    },
    "subtitles": {
        "language": ("language", None),
        "name": ("name", "track_name"),
        "default": ("flag-default", "default_track"),
        "forced": ("flag-forced", "forced_track"),
        "original": ("flag-original", "flag_original"),
        "hearing_impaired": ("flag-hearing-impaired", "flag_hearing_impaired"),
        "commentary": ("flag-commentary", "flag_commentary"),
    },
}
TEXT_FIELDS = ("language", "name")

# Other videos that MKVToolNix can copy into an MKV. It cannot read Windows Media (.wmv, .asf).
CONVERTIBLE = (
    ".mp4", ".m4v", ".mov", ".3gp", ".avi", ".divx", ".webm", ".ts", ".m2ts", ".mts",
    ".mpg", ".mpeg", ".vob", ".flv", ".ogv", ".ogm",
)


class MkvError(Exception):
    """A problem to show to the user. The file on disk is still the original."""


class MkvWarnings(MkvError):
    """mkvmerge finished but reported warnings, so the original was kept."""

    def __init__(self, warnings):
        super().__init__("MKVToolNix reported warnings while rewriting this file. The original was kept.")
        self.warnings = warnings


class Cancelled(Exception):
    pass


def version(path):
    """Identifies the exact state of a file, to notice changes made behind the editor's back."""
    st = os.stat(path)
    return f"{st.st_size}-{st.st_mtime_ns}"  # no inode: Unraid user shares do not keep those stable


def _run(args):
    try:
        return subprocess.run(args, capture_output=True, text=True, errors="replace", timeout=600, check=False)
    except subprocess.TimeoutExpired:
        raise MkvError(f"{args[0]} did not finish within 10 minutes.") from None


def _identify(path, matroska=True):
    proc = _run(["mkvmerge", "-J", path])
    try:
        info = json.loads(proc.stdout)
    except ValueError:
        raise MkvError("MKVToolNix could not read this file.") from None
    if info.get("errors"):
        raise MkvError(" ".join(info["errors"]))
    if not info.get("container", {}).get("supported"):
        raise MkvError("MKVToolNix does not support this file.")
    if matroska and info["container"]["type"] != "Matroska":
        raise MkvError("This is not a valid MKV file.")
    return info


def read(path, matroska=True):
    before = version(path)
    info = _identify(path, matroska)
    tracks = []
    for track in info["tracks"]:
        props = track["properties"]
        out = {
            "id": track["id"],
            "type": track["type"],
            "codec": track["codec"],
            "language": props.get("language_ietf") or props.get("language") or "und",
            "channels": props.get("audio_channels"),
            "dimensions": props.get("pixel_dimensions"),
        }
        for field, (_, key) in FIELDS.get(track["type"], {}).items():
            if field == "name":
                out[field] = props.get(key, "")
            elif key:
                out[field] = bool(props.get(key))
        tracks.append(out)
    st = os.stat(path)
    return {
        "version": before,
        "size": st.st_size,
        "links": st.st_nlink,
        "title": info["container"]["properties"].get("title", ""),
        "tracks": tracks,
    }


def validate(info, edits, remove):
    """Check a request against the file's real tracks. Returns edits keyed by integer track id."""
    if not isinstance(edits, dict) or not isinstance(remove, list):
        raise MkvError("Malformed request.")
    tracks = {t["id"]: t for t in info["tracks"]}
    for track_id in remove:
        if type(track_id) is not int or tracks.get(track_id, {}).get("type") != "audio":
            raise MkvError("Only audio tracks can be removed.")
    clean = {}
    for key, changes in edits.items():
        track = tracks.get(int(key)) if str(key).isdecimal() else None
        allowed = FIELDS.get(track["type"], {}) if track else {}
        if not isinstance(changes, dict) or not set(changes) <= set(allowed):
            raise MkvError(f"Track {key} does not support that change.")
        for field, value in changes.items():
            wanted = str if field in TEXT_FIELDS else bool
            if type(value) is not wanted:
                raise MkvError(f"Invalid value for {field}.")
            if wanted is str and any(ord(c) < 32 for c in value):
                raise MkvError(f"The {field} cannot contain control characters.")
        if changes.get("language") == "":
            raise MkvError("Choose a language, or use 'und' for undetermined.")
        if changes and track["id"] not in remove:
            clean[track["id"]] = changes
    return clean


def apply_edits(path, edits, ids=None):
    """Change headers in place. `ids` maps the edited track ids to their ids in `path`."""
    if not edits:
        return []
    tracks = {t["id"]: t for t in _identify(path)["tracks"]}
    args = ["mkvpropedit", path]
    for track_id, changes in edits.items():
        track = tracks[ids[track_id] if ids else track_id]
        args += ["--edit", f"track:@{track['properties']['number']}"]
        for field, value in changes.items():
            prop = FIELDS[track["type"]][field][0]
            if field == "name" and not value:
                args += ["--delete", prop]
            elif field in TEXT_FIELDS:
                args += ["--set", f"{prop}={value}"]
            else:
                args += ["--set", f"{prop}={int(value)}"]
    proc = _run(args)
    lines = proc.stdout.splitlines()
    if proc.returncode not in (0, 1):
        if "invalid language tag" in proc.stdout:
            raise MkvError("That is not a valid language code. Pick one from the list, or type one such as en or pt-BR.")
        errors = [line.removeprefix("Error: ") for line in lines if line.startswith("Error:")]
        raise MkvError(" ".join(errors) or "mkvpropedit failed.")
    return [line.removeprefix("Warning: ") for line in lines if line.startswith("Warning:")]


def check_writable(path, whole_folder=False):
    if not os.access(path, os.W_OK):
        raise MkvError("No permission to change this file. Check PUID, PGID and the file's owner.")
    if whole_folder and not os.access(os.path.dirname(path), os.W_OK):
        raise MkvError("No permission to write in this folder. Check PUID, PGID and the folder's owner.")


def _check_space(path, reason):
    if shutil.disk_usage(os.path.dirname(path)).free < os.stat(path).st_size:
        raise MkvError(f"Not enough free space. {reason} needs room for a second copy of the file.")


def _temp_path(path):
    return os.path.join(os.path.dirname(path), f"mkv-modifier-{uuid.uuid4().hex[:12]}.tmp")


def _merge(temp, args, on_progress, on_process, cancelled):
    """Run mkvmerge, writing to `temp`. Returns its warnings."""
    warnings, errors = [], []
    args = ["mkvmerge", "--gui-mode", "-o", temp, *args]
    proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
    with proc:
        if on_process:
            on_process(proc)
        for line in proc.stdout:
            line = line.strip()
            if line.startswith("#GUI#progress ") and on_progress:
                on_progress(int(line.split()[1].rstrip("%")))
            elif line.startswith("#GUI#warning "):
                warnings.append(line.removeprefix("#GUI#warning "))
            elif line.startswith("#GUI#error "):
                errors.append(line.removeprefix("#GUI#error "))
    if cancelled and cancelled():
        raise Cancelled
    if proc.returncode not in (0, 1):
        raise MkvError((" ".join(errors) or "mkvmerge failed.") + " The original was kept.")
    return warnings


def _finish(temp, source, st, before, cancelled):
    """Last steps before `temp` takes its final name: owner, mode, flush to disk, and a last look at the source."""
    os.chmod(temp, st.st_mode & 0o7777)
    try:
        os.chown(temp, st.st_uid, st.st_gid)
    except PermissionError:
        pass  # only root may give files away; the new file then belongs to PUID:PGID
    fd = os.open(temp, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    if cancelled and cancelled():
        raise Cancelled
    if version(source) != before:
        raise MkvError("The file was changed by another program in the meantime. Nothing was replaced.")


def remux(path, edits, remove, accept_warnings=False, on_progress=None, on_process=None, cancelled=None):
    """Rewrite the file without the tracks in `remove`.

    Everything happens on a temporary file next to the original. The original is only
    replaced, in one step, once the new file is complete and its contents were checked.
    """
    st = os.stat(path)
    before = version(path)
    _check_space(path, "Removing a track")
    source = _identify(path)
    kept = [t for t in source["tracks"] if t["id"] not in remove]
    kept_audio = [str(t["id"]) for t in kept if t["type"] == "audio"]
    if not kept:
        raise MkvError("A file needs at least one track.")
    args = ["--track-order", ",".join(f"0:{t['id']}" for t in kept)]
    args += ["--audio-tracks", ",".join(kept_audio)] if kept_audio else ["--no-audio"]
    args.append(path)

    temp = _temp_path(path)
    try:
        warnings = _merge(temp, args, on_progress, on_process, cancelled)
        if warnings and not accept_warnings:
            raise MkvWarnings(warnings)

        result = _identify(temp)
        same = (
            [t["type"] for t in result["tracks"]] == [t["type"] for t in kept]
            and len(result["attachments"]) == len(source["attachments"])
            and result["chapters"] == source["chapters"]
        )
        if not same:
            raise MkvError("The rewritten file did not have the expected contents. The original was kept.")
        ids = {old["id"]: new["id"] for old, new in zip(kept, result["tracks"])}
        warnings += apply_edits(temp, edits, ids)
        _finish(temp, path, st, before, cancelled)
        os.replace(temp, path)
        return warnings
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def _media_info(path):
    """What MediaInfo finds in a file: {"counts": {type: tracks}, "duration": seconds, "rotation": degrees}."""
    try:
        tracks = json.loads(_run(["mediainfo", "--Output=JSON", path]).stdout)["media"]["track"]
    except (ValueError, KeyError, TypeError):
        raise MkvError("MediaInfo could not read this file.") from None
    counts = {kind: sum(t["@type"] == kind for t in tracks) for kind in ("Video", "Audio", "Text", "Other")}
    general = next((t for t in tracks if t["@type"] == "General"), {})
    video = next((t for t in tracks if t["@type"] == "Video"), {})
    return {
        "counts": counts,
        "duration": float(general.get("Duration") or 0),
        "rotation": round(float(video.get("Rotation") or 0)) % 360,
    }


def _losses(before, after):
    """What the MKV lacks compared to the source. mkvmerge skips tracks it does not know without a word."""
    names = {"Video": "video track", "Audio": "audio track", "Text": "subtitle track", "Other": "data track, such as a timecode"}
    found = []
    for kind, name in names.items():
        missing = before["counts"][kind] - after["counts"][kind]
        if missing > 0:
            found.append(f"The MKV lacks {missing} {name}, because MKVToolNix does not support it.")
    shorter = before["duration"] - after["duration"]
    if shorter > max(2, before["duration"] / 100):
        found.append(f"The MKV is {shorter:.0f} seconds shorter than the original.")
    return found


def converted_path(path):
    return os.path.splitext(path)[0] + ".mkv"


def convert(path, delete_original=False, on_progress=None, on_process=None, cancelled=None):
    """Copy all tracks of another kind of video into a new MKV next to it, without re-encoding.

    The original is only deleted when asked, and never if anything might be missing from the MKV.
    """
    target = converted_path(path)
    if os.path.lexists(target):
        raise MkvError(f"{os.path.basename(target)} already exists in this folder.")
    st = os.stat(path)
    before = version(path)
    _check_space(path, "Converting")
    source = _media_info(path)

    args = []
    if source["rotation"]:  # phone videos; mkvmerge does not carry this over by itself
        video = next((t["id"] for t in _identify(path, matroska=False)["tracks"] if t["type"] == "video"), None)
        if video is not None:
            roll = 360 - source["rotation"]  # counter-clockwise, from -180 to 180
            args += ["--projection-pose-roll", f"{video}:{roll if roll <= 180 else roll - 360}"]
    # "=" stops mkvmerge from also adding files with a similar name, such as the next part of a DVD
    args += ["=", path]

    temp = _temp_path(path)
    try:
        notes = _merge(temp, args, on_progress, on_process, cancelled)
        if not _identify(temp)["tracks"]:
            raise MkvError("MKVToolNix found no video or audio that it can convert. The original was kept.")
        notes += _losses(source, _media_info(temp))
        _finish(temp, path, st, before, cancelled)
        if os.path.lexists(target):
            raise MkvError(f"{os.path.basename(target)} already exists in this folder.")
        os.rename(temp, target)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)

    if delete_original and notes:
        notes.append("The original was not deleted because of this.")
    elif delete_original:
        try:
            os.unlink(path)
        except OSError as err:
            notes.append(f"The original could not be deleted: {err.strerror}.")
    if source["rotation"]:
        notes.append("This video is marked as rotated. The MKV has the same mark, but some players ignore it.")
    return notes


def languages():
    """[code, name] pairs for the languages MKVToolNix knows, plus common regional variants."""
    found = [
        ["pt-BR", "Portuguese (Brazil)"], ["pt-PT", "Portuguese (Portugal)"],
        ["es-419", "Spanish (Latin America)"], ["es-ES", "Spanish (Spain)"],
        ["fr-CA", "French (Canada)"], ["en-US", "English (United States)"],
        ["en-GB", "English (United Kingdom)"],
        ["zh-Hans", "Chinese (Simplified)"], ["zh-Hant", "Chinese (Traditional)"],
    ]
    aliases = {}
    for line in _run(["mkvmerge", "--list-languages"]).stdout.splitlines()[2:]:
        name, iso3, iso2, iso1 = (part.strip() for part in line.rsplit("|", 3))
        if iso1 or iso2:  # leaves out thousands of rare languages; their codes can still be typed
            code = iso1 or iso3 or iso2
            found.append([code, name])
            aliases.update({alias: code for alias in (iso3, iso2) if alias and alias != code})
    found.sort(key=lambda item: item[1])
    return {"languages": found, "aliases": aliases}
