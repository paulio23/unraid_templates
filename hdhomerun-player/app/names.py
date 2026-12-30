"""The channel names that the owner of the server chose, from an editable file."""
import logging
import os
import re
import shutil

log = logging.getLogger("hdhomerun-player")

PREFILLED = os.path.join(os.path.dirname(os.path.abspath(__file__)), "channels.conf")
LINE = re.compile(r"(\d+(?:\.\d+)?)\s*=\s*(.*)")


def create(path):
    """Put the prefilled file where it can be edited, unless there is one or the folder is not mapped."""
    folder = os.path.dirname(path)
    if os.path.exists(path):
        return
    if not os.path.isdir(folder):
        log.warning("%s is not mapped to a folder on the server, so the channel names cannot be edited", folder)
        return
    try:
        shutil.copyfile(PREFILLED, path)
        os.chmod(path, 0o666)  # so that it can be edited over the network, like other files on Unraid
        log.info("Created %s", path)
    except OSError as err:
        log.warning("Creating %s failed: %s", path, err)


def read(path):
    """Channel number -> name. Reads the file every time, so that changes need no restart."""
    try:
        with open(path if os.path.exists(path) else PREFILLED, encoding="utf-8-sig", errors="replace") as file:
            lines = file.read().splitlines()
    except OSError as err:
        log.warning("Reading the channel names failed: %s", err)
        return {}
    names = {}
    for place, line in enumerate(map(str.strip, lines), 1):
        if not line or line.startswith("#"):
            continue
        if match := LINE.fullmatch(line):
            names[match[1]] = match[2]
        else:
            log.warning("%s: line %d is not like \"3.1 = CBS (WFSB)\", so it is ignored: %s",
                        os.path.basename(path), place, line[:100])
    return names
