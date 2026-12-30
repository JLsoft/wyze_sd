#!/usr/bin/env python3
"""Browse and batch-download a Wyze Cam v3 SD card over the local network.

Uses the camera's built-in web server:
    listing:  http://CAMERA/cgi-bin/hello.cgi?name=/some/folder
    files:    http://CAMERA/SDPath/some/folder/file.mp4

Usage:
    python3 wyze_sd.py 192.168.1.50
    python3 wyze_sd.py 192.168.1.50 -o ~/wyze-footage
    python3 wyze_sd.py 192.168.1.50 --dump /          # show the raw listing

For a file that already exists locally you are asked whether to overwrite or
skip it (see --existing). Interrupted downloads are kept as
NAME.part and continued the next time the same file is downloaded.

Standard library only. On Windows first run:  pip install windows-curses
"""

import argparse
import http.client
import os
import posixpath
import re
import sys
import time
import urllib.error
import urllib.request
from html.parser import HTMLParser
from urllib.parse import quote

try:
    import curses
except ImportError as error:
    if os.name == "nt":
        sys.exit("This script needs the 'curses' module, which Python for Windows "
                 "does not include.\nInstall it with this command, then run the "
                 "script again:\n\n"
                 f'    "{sys.executable}" -m pip install windows-curses\n\n'
                 "(In PowerShell, put  &  and a space in front of that command.)")
    sys.exit(f"This Python cannot load the 'curses' module: {error}\n"
             "Use a Python build that includes curses, such as your "
             "distribution's python3 package.")

NET_ERRORS = (OSError, http.client.HTTPException)  # URLError is an OSError
CHUNK = 64 * 1024
OVERLAP = 4 * 1024        # bytes re-checked when resuming a partial file


# --------------------------------------------------------------------------
# Listing parser
# --------------------------------------------------------------------------
# hello.cgi returns one heading per entry, with no links:
#     <h2>20261224</h2>          a folder
#     <h1>00.mp4</h1>            a file
#     <h1>OpenDir faile</h1>     the path is not a folder or cannot be opened

class ListingError(OSError):
    pass


class _Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.title, self.headings, self._tag = "", [], None

    def handle_starttag(self, tag, attrs):
        if tag in ("title", "h1", "h2"):
            self._tag = tag
            if tag != "title":
                self.headings.append([tag, ""])

    def handle_endtag(self, tag):
        if tag == self._tag:
            self._tag = None

    def handle_data(self, data):
        if self._tag == "title":
            self.title += data
        elif self._tag:
            self.headings[-1][1] += data


def join(folder, name):
    return f"{folder}/{name}" if folder else name


def safe_name(name):
    """True if a name from the camera is a plain single path component."""
    return (name not in ("", ".", "..") and "/" not in name and "\\" not in name
            and not any(ord(c) < 32 for c in name))


def parse_listing(body):
    """Return {name: is_dir} from a hello.cgi page."""
    page = _Page()
    page.feed(body)
    page.close()
    if page.title.strip() != "CGI Output":
        raise ListingError("not a camera directory listing")
    entries = {}
    for tag, text in page.headings:
        name = text.strip()
        if tag == "h1" and name.startswith("OpenDir fail"):
            raise ListingError("the camera could not open this folder")
        if safe_name(name):
            entries[name] = tag == "h2"
    return entries


# --------------------------------------------------------------------------
# Camera access
# --------------------------------------------------------------------------

class Camera:
    def __init__(self, host, timeout=20):
        if "://" not in host:
            host = "http://" + host
        self.base = host.rstrip("/")
        self.timeout = timeout
        self.cache = {}
        # The camera is on the LAN, so ignore any system proxy settings.
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def open(self, url):
        return self.opener.open(url, timeout=self.timeout)

    def raw_listing(self, folder):
        url = f"{self.base}/cgi-bin/hello.cgi?name=/{quote(folder)}"
        with self.open(url) as response:
            return response.read().decode("utf-8", "replace"), url

    def listdir(self, folder, refresh=False):
        """Sorted list of (name, is_dir): folders first."""
        if refresh or folder not in self.cache:
            body, _ = self.raw_listing(folder)
            self.cache[folder] = sorted(parse_listing(body).items(),
                                        key=lambda e: (not e[1], e[0].lower()))
        return self.cache[folder]

    def file_url(self, path):
        return f"{self.base}/SDPath/{quote(path)}"

    def size(self, path):
        """Size of a file on the camera from its headers, or None if unknown."""
        request = urllib.request.Request(self.file_url(path), method="HEAD")
        try:
            with self.open(request) as response:
                return _length(response)
        except (ValueError, *NET_ERRORS):
            return None


# --------------------------------------------------------------------------
# Selection
# --------------------------------------------------------------------------

class Selection:
    """Marks are inherited: marking a folder covers everything inside it,
    and individual children can then be unmarked again."""

    def __init__(self):
        self.marks = {}                           # path -> (selected, is_dir)

    def is_selected(self, path):
        while path:
            if path in self.marks:
                return self.marks[path][0]
            path = posixpath.dirname(path)
        return False

    def is_partial(self, path):
        state = self.is_selected(path)
        return any(p.startswith(path + "/") and v[0] != state
                   for p, v in self.marks.items())

    def set(self, path, is_dir, selected):
        for child in [p for p in self.marks if p.startswith(path + "/")]:
            del self.marks[child]
        self.marks.pop(path, None)
        if self.is_selected(path) != selected:
            self.marks[path] = (selected, is_dir)

    def clear(self):
        self.marks.clear()

    def roots(self):
        return sorted((p, d) for p, (on, d) in self.marks.items() if on)

    def expand(self, camera, progress=lambda folder, count: None):
        """Walk marked folders. Returns (file paths, empty folders, errors)."""
        files, empty, errors = set(), set(), []
        stack = self.roots()
        seen = set()
        while stack:
            path, is_dir = stack.pop()
            if not is_dir:
                files.add(path)
                continue
            if path in seen or path.count("/") > 20:
                continue
            seen.add(path)
            progress(path, len(files))
            try:
                children = camera.listdir(path, refresh=True)
            except NET_ERRORS as error:
                errors.append(f"{path}/: {error}")
                continue
            if not children:
                empty.add(path)
            for name, child_is_dir in children:
                child = join(path, name)
                if self.marks.get(child, (True,))[0]:
                    stack.append((child, child_is_dir))
        return sorted(files), sorted(empty), errors


# --------------------------------------------------------------------------
# Downloading
# --------------------------------------------------------------------------

class Cancelled(Exception):
    pass


def local_path(dest, path):
    parts = path.split("/")
    if os.name == "nt":
        parts = [re.sub(r'[<>:"|?*]', "_", p) for p in parts]
    return os.path.join(dest, *parts)


def _length(response):
    value = response.headers.get("Content-Length")
    return int(value) if value else None


def _open_from(camera, url, part):
    """Open `url`, continuing after what is already in `part` if possible.

    Returns (response, bytes_to_keep, total_size_or_None).
    """
    have = os.path.getsize(part) if os.path.isfile(part) else 0
    if have:
        # Ask for the last few saved bytes again, to check they still match.
        start = have - min(have, OVERLAP)
        request = urllib.request.Request(url, headers={"Range": f"bytes={start}-"})
        try:
            response = camera.open(request)
        except urllib.error.HTTPError as error:
            if error.code != 416:                 # 416: part is longer than file
                raise
        else:
            match = re.match(r"bytes (\d+)-\d+/(\d+)$",
                             response.headers.get("Content-Range") or "")
            if response.status == 200:            # server ignored the Range
                return response, 0, _length(response)
            if response.status == 206 and match and int(match.group(1)) == start:
                with open(part, "rb") as saved:
                    saved.seek(start)
                    tail = saved.read()
                if response.read(len(tail)) == tail:
                    return response, have, int(match.group(2))
            response.close()                      # file changed, or bad reply
    response = camera.open(url)
    return response, 0, _length(response)


def download_file(camera, path, dest, progress, retries=3, overwrite=None):
    """Download one file. Returns 'ok', 'resumed' or 'skipped'.

    If the file already exists, `overwrite(target)` decides: True replaces it,
    False skips it. Without `overwrite`, it is skipped when the size matches.

    Data goes into NAME.part, which is renamed once complete and left in place
    after a failure or cancel so that a later run can continue it.
    """
    target = local_path(dest, path)
    part = target + ".part"
    url = camera.file_url(path)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    resumed = False
    exists = os.path.isfile(target)
    if exists and overwrite and not overwrite(target):
        return "skipped"
    for attempt in range(1, retries + 1):
        try:
            if exists and not overwrite:
                with camera.open(url) as response:   # headers only are used
                    if _length(response) == os.path.getsize(target):
                        _remove(part)
                        return "skipped"
            response, done, total = _open_from(camera, url, part)
            with response:
                resumed = resumed or done > 0
                with open(part, "ab" if done else "wb") as out:
                    while True:
                        chunk = response.read(CHUNK)
                        if not chunk:
                            break
                        out.write(chunk)
                        done += len(chunk)
                        progress(done, total)
                if total is not None and done != total:
                    raise OSError(f"incomplete: got {done} of {total} bytes")
            os.replace(part, target)
            return "resumed" if resumed else "ok"
        except NET_ERRORS as error:
            gone = isinstance(error, urllib.error.HTTPError) and error.code == 404
            if gone or attempt == retries:
                raise
            time.sleep(attempt)


def _remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


def human(size):
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024


# --------------------------------------------------------------------------
# Terminal interface
# --------------------------------------------------------------------------

# All of these exist in the classic DOS character set (code page 437), so Linux
# terminals and Windows console fonts both have them.
FANCY = dict(tl="╔", tr="╗", bl="╚", br="╝", h="═", v="║", ml="╟", mr="╢",
             mh="─", sep="│", on="■", part="▒", folder="►", file="·",
             up="▲", down="▼", thumb="█", track="░", full="█", empty="░",
             keys_move="↑↓", keys_open="→", keys_back="←")
PLAIN = dict(tl="+", tr="+", bl="+", br="+", h="=", v="|", ml="+", mr="+",
             mh="-", sep="|", on="x", part="~", folder=">", file=" ",
             up="^", down="v", thumb="#", track=".", full="#", empty=".",
             keys_move="Up/Dn", keys_open="Right", keys_back="Left")


def progress_bar(glyphs, fraction, width):
    filled = int(max(0.0, min(fraction, 1.0)) * width)
    return glyphs["full"] * filled + glyphs["empty"] * (width - filled)


# style name: (foreground, background, extra attribute); -1 = terminal default
STYLES = {
    "frame":   ("CYAN", -1, 0),
    "title":   ("YELLOW", -1, curses.A_BOLD),
    "path":    ("WHITE", -1, curses.A_BOLD),
    "count":   ("YELLOW", -1, 0),
    "folder":  ("YELLOW", -1, curses.A_BOLD),
    "file":    ("WHITE", -1, 0),
    "marked":  ("GREEN", -1, curses.A_BOLD),
    "partial": ("MAGENTA", -1, curses.A_BOLD),
    "cursor":  ("BLACK", "CYAN", 0),
    "label":   ("CYAN", -1, 0),
    "key":     ("CYAN", -1, curses.A_BOLD),
    "text":    ("WHITE", -1, 0),
    "info":    ("CYAN", -1, curses.A_BOLD),
    "ok":      ("GREEN", -1, curses.A_BOLD),
    "warn":    ("YELLOW", -1, curses.A_BOLD),
    "error":   ("RED", -1, curses.A_BOLD),
    "bar":     ("GREEN", -1, 0),
    "track":   ("BLUE", -1, 0),
}
# what each style looks like when color is off
MONO = {"cursor": curses.A_REVERSE, "path": curses.A_BOLD, "info": curses.A_BOLD,
        "ok": curses.A_BOLD, "warn": curses.A_BOLD, "error": curses.A_BOLD}


def make_styles(use_color):
    """Return {style name: curses attribute}."""
    styles = {name: MONO.get(name, 0) for name in STYLES}
    if not use_color:
        return styles
    try:
        if not curses.has_colors():
            return styles
        curses.start_color()
        try:
            curses.use_default_colors()
            default_fg = default_bg = -1
        except curses.error:
            default_fg, default_bg = curses.COLOR_WHITE, curses.COLOR_BLACK
        pairs = {}
        for name, (fg, bg, extra) in STYLES.items():
            colors = (default_fg if fg == -1 else getattr(curses, "COLOR_" + fg),
                      default_bg if bg == -1 else getattr(curses, "COLOR_" + bg))
            if colors not in pairs:
                pairs[colors] = len(pairs) + 1
                curses.init_pair(pairs[colors], *colors)
            styles[name] = curses.color_pair(pairs[colors]) | extra
    except curses.error:
        return {name: MONO.get(name, 0) for name in STYLES}
    return styles


class Browser:
    MIN_WIDTH, MIN_HEIGHT = 68, 13
    FIXED_ROWS = 11                  # every row that is not part of the file list

    def __init__(self, screen, camera, dest, ascii_only=False, existing="ask",
                 color=True):
        self.screen, self.camera, self.dest = screen, camera, dest
        self.selection = Selection()
        self.existing = existing     # what to do about files already here
        self.policy = existing       # the same, for the batch in progress
        self.folder, self.entries = "", []
        self.cursor, self.top = 0, 0
        self.positions = {}
        self.message, self.tone = "", "info"
        self.style = make_styles(color)
        self.glyphs = PLAIN if ascii_only else FANCY
        try:                         # fall back if the terminal can't encode them
            "".join(self.glyphs.values()).encode(screen.encoding)
        except (UnicodeError, LookupError, AttributeError):
            self.glyphs = PLAIN
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        screen.keypad(True)

    # -- drawing primitives ------------------------------------------------

    def put(self, y, x, text, attr=0):
        try:
            self.screen.addstr(y, x, text, attr)
        except curses.error:         # also raised after writing the last cell
            pass

    def row(self, y, content="", right=None, fill=None):
        """A line between the side borders.

        `content` is a list of (text, style name) pieces, or one plain string.
        `right` is a (text, style) pair replacing the right border, and `fill`
        a style that overrides everything inside the line (the cursor bar).
        """
        width = self.screen.getmaxyx()[1]
        inner = max(0, width - 4)
        if isinstance(content, str):
            content = [(content, "text")]
        edge, frame = self.glyphs["v"], self.style["frame"]
        self.put(y, 0, edge, frame)
        self.put(y, 1, " ")
        used = 0
        for text, style in content:
            text = text[:inner - used]
            if text:
                self.put(y, 2 + used, text, self.style[fill or style])
                used += len(text)
        self.put(y, 2 + used, " " * (inner - used),
                 self.style[fill] if fill else 0)
        self.put(y, width - 2, " ")
        text, style = right or (edge, "frame")
        self.put(y, width - 1, text, self.style[style])

    def rule(self, y, left, fill, right, title=()):
        width = self.screen.getmaxyx()[1]
        line = self.glyphs[fill] * max(0, width - 2)
        self.put(y, 0, self.glyphs[left] + line + self.glyphs[right],
                 self.style["frame"])
        x = 3
        for text, style in title:
            text = text[:max(0, width - 3 - x)]
            self.put(y, x, text, self.style[style])
            x += len(text)

    def too_small(self):
        height, width = self.screen.getmaxyx()
        return height < self.MIN_HEIGHT or width < self.MIN_WIDTH

    def list_rows(self):
        return max(1, self.screen.getmaxyx()[0] - self.FIXED_ROWS)

    def status(self, text, second="", tone="info"):
        """Update only the two message lines (used while busy)."""
        if not self.too_small():
            y = self.screen.getmaxyx()[0] - 6
            self.row(y, [(text, tone)])
            self.row(y + 1, second)
        else:
            self.put(0, 0, text[:max(0, self.screen.getmaxyx()[1] - 1)],
                     self.style[tone])
            self.screen.clrtoeol()
        self.screen.refresh()

    def say(self, message, tone="info"):
        """Set the message shown until the next action."""
        self.message, self.tone = message, tone

    def keys(self, *pairs):
        """Build colored pieces from (key, description) pairs."""
        pieces = []
        for key, description in pairs:
            pieces += [(key, "key"), (f" {description}  ", "text")]
        return pieces

    # -- full screen -------------------------------------------------------

    def draw(self):
        g = self.glyphs
        height, width = self.screen.getmaxyx()
        rows = self.list_rows()
        self.cursor = max(0, min(self.cursor, len(self.entries) - 1))
        if self.cursor < self.top:
            self.top = self.cursor
        elif self.cursor >= self.top + rows:
            self.top = self.cursor - rows + 1
        self.top = max(0, min(self.top, len(self.entries) - rows))
        self.screen.erase()
        if self.too_small():
            self.put(0, 0, "Enlarge the window (q quits)", self.style["warn"])
            self.screen.refresh()
            return

        self.rule(0, "tl", "h", "tr", [(" Wyze SD Browser ", "title"),
                                       (g["sep"], "frame"),
                                       (f" {self.camera.base} ", "info")])
        position = f"{self.cursor + 1}/{len(self.entries)}" if self.entries else "0/0"
        self.row(1, [("SD:", "label"), (f"/{self.folder}", "path")])
        self.put(1, width - 2 - len(position), position, self.style["count"])
        self.rule(2, "ml", "mh", "mr")

        scrolls = len(self.entries) > rows
        if scrolls:                  # scrollbar replaces the right border
            thumb = max(1, (rows - 2) * rows // len(self.entries))
            start = (rows - 2 - thumb) * self.top // (len(self.entries) - rows)
        for row in range(rows):
            pieces, edge, fill = [], None, None
            index = self.top + row
            if index < len(self.entries):
                name, is_dir = self.entries[index]
                path = join(self.folder, name)
                selected = self.selection.is_selected(path)
                partial = is_dir and self.selection.is_partial(path)
                state = "partial" if partial else "marked" if selected else None
                mark = g["part"] if partial else g["on"] if selected else " "
                kind = "folder" if is_dir else "file"
                pieces = [("[", "frame"), (mark, state or "text"), ("] ", "frame"),
                          (f"{g[kind]} {name}{'/' if is_dir else ''}",
                           state or kind)]
                fill = "cursor" if index == self.cursor else None
            elif not self.entries and row == 1:
                pieces = [("(nothing listed here)", "warn")]
            if scrolls:
                if row == 0:
                    edge = (g["up"], "key")
                elif row == rows - 1:
                    edge = (g["down"], "key")
                elif start <= row - 1 < start + thumb:
                    edge = (g["thumb"], "frame")
                else:
                    edge = (g["track"], "track")
            self.row(3 + row, pieces, edge, fill)

        y = 3 + rows
        roots = self.selection.roots()
        folders = sum(1 for _, d in roots if d)
        self.rule(y, "ml", "mh", "mr")
        self.row(y + 1, [("Marked: ", "label"),
                         (f"{folders} folder(s), {len(roots) - folders} file(s)",
                          "marked" if roots else "text"),
                         (f"  {g['sep']}  ", "frame"),
                         ("Save to: ", "label"), (self.dest, "path")])
        self.status(self.message, tone=self.tone)
        self.rule(y + 4, "ml", "mh", "mr")
        self.row(y + 5, self.keys((g["keys_move"], "Move"), (g["keys_open"], "Open"),
                                  (g["keys_back"], "Back"), ("PgUp/PgDn", "Page"),
                                  ("Home/End", "Jump")))
        self.row(y + 6, self.keys(("Space", "Mark"), ("A", "All"), ("N", "None"),
                                  ("C", "Clear"), ("D", "Get"), ("R", "Reload"),
                                  ("Q", "Quit")))
        self.rule(height - 1, "bl", "h", "br")
        self.screen.refresh()

    def go(self, folder, refresh=False):
        self.status(f"Loading /{folder} ...")
        try:
            entries = self.camera.listdir(folder, refresh)
        except NET_ERRORS as error:
            self.say(f"Cannot list /{folder}: {error}", "error")
            return
        self.positions[self.folder] = (self.cursor, self.top)
        self.folder, self.entries = folder, entries
        self.cursor, self.top = self.positions.get(folder, (0, 0))
        self.say("" if entries else
                 f"No entries. If that's wrong, quit and run with --dump /{folder}",
                 "warn")

    def check_cancel(self):
        self.screen.nodelay(True)
        key = self.screen.getch()
        self.screen.nodelay(False)
        if key == curses.KEY_RESIZE:
            self.resized()
            self.draw()
        if key in (27, ord("q")):
            raise Cancelled

    def resized(self):
        if os.name == "nt":          # windows-curses needs to be told
            try:
                curses.resize_term(0, 0)
            except curses.error:
                pass

    def decide(self, path, target):
        """True to overwrite the existing local file, False to skip it."""
        if self.policy != "ask":
            return self.policy == "overwrite"
        local, remote = os.path.getsize(target), self.camera.size(path)
        if remote is None:
            note = "camera size unknown"
        elif remote == local:
            note = "same size"
        else:
            note = f"here {human(local)}, camera {human(remote)}"
        curses.flushinp()            # earlier keypresses must not answer this
        while True:
            choices = []
            for key, label in (("[O]", "verwrite "), ("[S]", "kip "),
                               ("[A]", " overwrite all "), ("[N]", " skip all "),
                               ("[Q]", " cancel")):
                choices += [(key, "key"), (label, "text")]
            self.status(f"Exists ({note}): {path}", choices, "warn")
            key = self.screen.getch()
            if key == curses.KEY_RESIZE:
                self.resized()
                self.draw()
                continue
            answer = chr(key).lower() if 0 <= key < 256 else ""
            if answer in ("q", "\x1b"):
                raise Cancelled
            if answer in ("a", "n"):
                self.policy = "overwrite" if answer == "a" else "skip"
            if answer in ("o", "a"):
                return True
            if answer in ("s", "n"):
                return False

    def download(self):
        if not self.selection.roots():
            self.say("Nothing marked. Press Space to mark files or folders.", "warn")
            return

        def scanning(folder, count):
            self.check_cancel()
            self.status(f"Scanning /{folder}", f"{count} files so far  (q cancels)")

        counts = {"ok": 0, "resumed": 0, "skipped": 0}
        self.policy = self.existing  # "all" answers last for one batch only
        try:
            files, empty, errors = self.selection.expand(self.camera, scanning)
            self.draw()
            self.status(f"Download {len(files)} file(s)? (y/n)",
                        [(f"{len(errors)} folder(s) unreadable", "error")]
                        if errors else "", "warn")
            if self.screen.getch() not in (ord("y"), ord("Y")):
                self.say("Download not started.", "warn")
                return
            for folder in empty:
                os.makedirs(local_path(self.dest, folder), exist_ok=True)
            for number, path in enumerate(files, 1):
                last = [0.0]

                def progress(done, total, path=path, number=number):
                    self.check_cancel()
                    if time.monotonic() - last[0] < 0.2 and done != total:
                        return
                    last[0] = time.monotonic()
                    amount, pieces = human(done), []
                    if total:
                        width = max(10, min(30, self.screen.getmaxyx()[1] - 44))
                        bar = progress_bar(self.glyphs, done / total, width)
                        filled = int(min(done / total, 1.0) * width)
                        pieces = [(bar[:filled], "bar"), (bar[filled:], "track"),
                                  (f" {100 * done // total:3}%  ", "ok")]
                        amount += f" / {human(total)}"
                    self.status(f"[{number}/{len(files)}] {path}",
                                pieces + [(amount, "count"),
                                          ("  (q cancels)", "text")])

                self.check_cancel()
                self.status(f"[{number}/{len(files)}] {path}", "(q cancels)")
                try:
                    overwrite = None
                    if self.existing != "auto":
                        def overwrite(target, path=path):
                            return self.decide(path, target)
                    counts[download_file(self.camera, path, self.dest, progress,
                                         overwrite=overwrite)] += 1
                except NET_ERRORS as error:
                    errors.append(f"{path}: {error}")
        except Cancelled:
            self.say(f"Cancelled after {counts['ok'] + counts['resumed']} "
                     "file(s). Press d to resume.", "warn")
            return
        except OSError as error:                  # e.g. cannot create folder
            self.say(f"Local file error: {error}", "error")
            return
        self.say(f"Done: {counts['ok']} new, {counts['resumed']} resumed, "
                 f"{counts['skipped']} skipped, {len(errors)} failed.",
                 "error" if errors else "ok")
        if errors:
            log = os.path.join(self.dest, "wyze_sd_errors.log")
            try:
                os.makedirs(self.dest, exist_ok=True)
                with open(log, "w", encoding="utf-8") as out:
                    out.write("\n".join(errors) + "\n")
                self.message += f" See {log}"
            except OSError:
                self.message += f" First: {errors[0]}"
        else:
            self.selection.clear()

    def run(self):
        self.go("")
        while True:
            self.draw()
            key = self.screen.getch()
            page = self.list_rows()
            current = self.entries[self.cursor] if self.entries else None
            if key in (ord("q"), ord("Q")):
                return
            elif key == curses.KEY_RESIZE:
                self.resized()
            elif key in (curses.KEY_UP, ord("k")):
                self.cursor -= 1
            elif key in (curses.KEY_DOWN, ord("j")):
                self.cursor += 1
            elif key == curses.KEY_PPAGE:
                self.cursor -= page
            elif key == curses.KEY_NPAGE:
                self.cursor += page
            elif key in (curses.KEY_HOME, ord("g")):
                self.cursor = 0
            elif key in (curses.KEY_END, ord("G")):
                self.cursor = len(self.entries) - 1
            elif key in (curses.KEY_RIGHT, curses.KEY_ENTER, 10, 13, ord("l")):
                if current and current[1]:
                    self.go(join(self.folder, current[0]))
            elif key in (curses.KEY_LEFT, curses.KEY_BACKSPACE, 8, 127, ord("h")):
                if self.folder:
                    self.go(posixpath.dirname(self.folder))
            elif key == ord(" ") and current:
                path = join(self.folder, current[0])
                on = self.selection.is_selected(path) and not (
                    current[1] and self.selection.is_partial(path))
                self.selection.set(path, current[1], not on)
                self.cursor += 1
            elif key in (ord("a"), ord("n")):
                for name, is_dir in self.entries:
                    self.selection.set(join(self.folder, name), is_dir,
                                       key == ord("a"))
            elif key == ord("c"):
                self.selection.clear()
                self.say("All marks cleared.")
            elif key == ord("r"):
                self.go(self.folder, refresh=True)
            elif key == ord("d"):
                self.download()


def main():
    parser = argparse.ArgumentParser(
        description="Browse and download a Wyze Cam v3 SD card over the LAN.")
    parser.add_argument("camera", help="camera IP address, hostname or URL")
    parser.add_argument("-o", "--output", default="wyze_sd",
                        help="local download folder (default: ./wyze_sd)")
    parser.add_argument("--timeout", type=float, default=20,
                        help="network timeout in seconds (default: 20)")
    parser.add_argument("--existing", default="ask",
                        choices=["ask", "skip", "overwrite", "auto"],
                        help="for files already downloaded: ask (default), skip, "
                             "overwrite, or auto (skip only if the size matches)")
    parser.add_argument("--ascii", action="store_true",
                        help="draw with plain ASCII instead of line graphics")
    parser.add_argument("--no-color", action="store_true",
                        help="disable colors (also done if NO_COLOR is set)")
    parser.add_argument("--dump", metavar="FOLDER",
                        help="print the raw listing for FOLDER and exit")
    args = parser.parse_args()
    camera = Camera(args.camera, args.timeout)
    dest = os.path.abspath(os.path.expanduser(args.output))

    try:                                          # fail early with a clear message
        body, url = camera.raw_listing((args.dump or "").strip("/"))
    except (ValueError, *NET_ERRORS) as error:
        sys.exit(f"Cannot reach the camera's web server at {camera.base}: {error}\n"
                 "Check the IP address, that an SD card is inserted, and that the "
                 "web server is running (see the notes that came with this script).")

    if args.dump is not None:
        print(f"# {url}\n{body}")
        try:
            print(f"# parsed (True = folder): {parse_listing(body)}")
        except ListingError as error:
            print(f"# {error}")
        return

    os.environ.setdefault("ESCDELAY", "25")
    color = not (args.no_color or os.environ.get("NO_COLOR"))
    try:
        curses.wrapper(lambda screen: Browser(screen, camera, dest, args.ascii,
                                              args.existing, color).run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
