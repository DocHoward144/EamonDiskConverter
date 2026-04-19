#!/usr/bin/env python3
"""
eamon_convert.py — Convert an Eamon Apple ][ disk image (.dsk) to Eamon 2K26 JSON.

Usage:
    python3 eamon_convert.py <diskimage.dsk> [output.json]

If no output filename is given, the JSON is written to the same directory
as the disk image, with the adventure name as the filename.

Supports standard DOS 3.3 disk images (143,360 bytes, 35 tracks × 16 sectors × 256 bytes).
Community adventures and Don Brown's originals both use the same data file layout.

Output conforms to the ExportableAdventure schema consumed by Dungeon Designer Diskette
and Eamon 2K26.
"""

import json
import pathlib
import re
import struct
import sys
from dataclasses import dataclass, field, asdict
from typing import Optional


# ---------------------------------------------------------------------------
# DOS 3.3 disk geometry
# ---------------------------------------------------------------------------

TRACKS       = 35
SECTORS      = 16
SECTOR_BYTES = 256
DISK_BYTES   = TRACKS * SECTORS * SECTOR_BYTES   # 143,360

# Sector interleave table — physical disk order (used by some images)
INTERLEAVE = [0, 13, 11, 9, 7, 5, 3, 1, 14, 12, 10, 8, 6, 4, 2, 15]

# Most modern .dsk images (from the Eamon wiki, AppleWin, CiderPress, Virtual II)
# store sectors in LINEAR order (0-15 per track, no interleave).  Actual physical-
# disk images use the interleave above.  We auto-detect which is correct by
# checking whether the VTOC on track 17 sector 0 looks valid under each scheme.

_USE_INTERLEAVE: bool = False   # set by detect_sector_order()


def read_sector(image: bytes, track: int, sector: int,
                interleave: bool | None = None) -> bytes:
    """Return 256 bytes for the given track/sector."""
    use = _USE_INTERLEAVE if interleave is None else interleave
    phys = INTERLEAVE[sector] if use else sector
    offset = (track * SECTORS + phys) * SECTOR_BYTES
    return image[offset : offset + SECTOR_BYTES]


def detect_sector_order(image: bytes) -> bool:
    """
    Return True if the image uses physical-disk interleave, False if linear.
    Reads the VTOC at T17 S0 under both schemes and picks whichever produces
    a plausible DOS 3.3 VTOC (magic bytes, sane track/sector counts).
    """
    def vtoc_ok(interleave: bool) -> bool:
        sec = read_sector(image, 17, 0, interleave=interleave)
        # Byte 0x01: first catalog track  (should be 17)
        # Byte 0x02: first catalog sector (should be 15)
        # Byte 0x27: number of tracks     (should be 35)
        # Byte 0x28: sectors per track    (should be 16)
        # Byte 0x03: DOS version          (should be 3)
        return (sec[0x01] == 17 and sec[0x02] == 15 and
                sec[0x27] == 35 and sec[0x28] == 16)

    if vtoc_ok(False):
        return False   # linear — most common for modern images
    if vtoc_ok(True):
        return True    # interleaved — genuine physical-order image
    # Neither matched cleanly; default to linear and let the caller handle errors
    return False


# ---------------------------------------------------------------------------
# DOS 3.3 directory / VTOC parsing
# ---------------------------------------------------------------------------

VTOC_TRACK   = 17
VTOC_SECTOR  = 0
DIR_TRACK    = 17
DIR_SECTOR   = 15   # First directory sector (VTOC points here, but 15 is standard)

FILE_TYPE_TEXT   = 0x00
FILE_TYPE_INT    = 0x01
FILE_TYPE_APPLESOF = 0x02
FILE_TYPE_BINARY = 0x04


@dataclass
class DosEntry:
    name: str
    file_type: int
    track: int
    sector: int
    sector_count: int


def parse_directory(image: bytes) -> list[DosEntry]:
    """Walk the DOS 3.3 directory and return all file entries."""
    entries = []
    vtoc = read_sector(image, VTOC_TRACK, VTOC_SECTOR)
    cat_track  = vtoc[0x01]
    cat_sector = vtoc[0x02]

    visited = set()
    while cat_track != 0:
        if (cat_track, cat_sector) in visited:
            break
        visited.add((cat_track, cat_sector))

        sec = read_sector(image, cat_track, cat_sector)
        cat_track  = sec[0x01]
        cat_sector = sec[0x02]

        for slot in range(7):
            base = 0x0B + slot * 0x23
            entry = sec[base : base + 0x23]
            if entry[0x00] in (0x00, 0xFF):   # unused or deleted
                continue
            ftype = entry[0x02] & 0x7F
            t     = entry[0x00]
            s     = entry[0x01]
            # Name is 30 bytes, high-bit ASCII
            raw_name = entry[0x03 : 0x21]
            name = "".join(chr(b & 0x7F) for b in raw_name).rstrip()
            count = struct.unpack_from("<H", entry, 0x21)[0]
            entries.append(DosEntry(name=name, file_type=ftype,
                                    track=t, sector=s, sector_count=count))
    return entries


def read_file_sectors(image: bytes, track: int, sector: int) -> bytes:
    """Follow the sector chain and return the complete file payload."""
    chunks = []
    visited = set()
    while track != 0:
        if (track, sector) in visited:
            break
        visited.add((track, sector))
        tslist = read_sector(image, track, sector)
        next_track  = tslist[0x01]
        next_sector = tslist[0x02]
        # Each T/S list sector holds up to 122 (track, sector) pairs starting at 0x0C
        for i in range(122):
            base = 0x0C + i * 2
            dt = tslist[base]
            ds = tslist[base + 1]
            if dt == 0 and ds == 0:
                break
            chunks.append(read_sector(image, dt, ds))
        track  = next_track
        sector = next_sector
    return b"".join(chunks)


def read_text_file(image: bytes, entry: DosEntry) -> str:
    """
    Read a DOS 3.3 TEXT file and return it as a plain Python string.

    DOS 3.3 text files store high-bit ASCII with 0x0D line endings.
    Each 256-byte data sector begins with two bytes used by the sequential-
    access machinery (a record-length byte and a forward-link sector byte).
    These are NOT content — skip the first 2 bytes of every sector.

    We stop at a run of 0x00 bytes that fills the rest of a sector (normal
    EOF padding), but don't stop on isolated 0x00s which can appear as
    valid padding within a record in some adventures.
    """
    raw_sectors = []
    track, sector = entry.track, entry.sector
    visited = set()
    while track != 0:
        if (track, sector) in visited:
            break
        visited.add((track, sector))
        tslist = read_sector(image, track, sector)
        next_track  = tslist[0x01]
        next_sector = tslist[0x02]
        for i in range(122):
            base = 0x0C + i * 2
            dt = tslist[base]
            ds = tslist[base + 1]
            if dt == 0 and ds == 0:
                break
            data = read_sector(image, dt, ds)
            # Skip first 2 bytes (sequential-access metadata)
            raw_sectors.append(data)
        track  = next_track
        sector = next_sector

    chars = []
    for sector_data in raw_sectors:
        # If the entire sector content is zeroes, it's EOF padding — stop
        if all(b == 0x00 for b in sector_data):
            break
        for b in sector_data:
            if b == 0x00:
                continue   # skip isolated nulls (inter-record padding)
            c = b & 0x7F
            if c == 0x0D:
                chars.append("\n")
            elif 32 <= c < 127:
                chars.append(chr(c))
            # else: non-printable, skip
    return "".join(chars)


# ---------------------------------------------------------------------------
# Eamon data file names
# Brown used slightly different names across his adventures and the community
# authors added more variation still.  We resolve by trying candidates in order.
# ---------------------------------------------------------------------------

PROGRAM_FILE = "MAIN PGM"   # may contain adventure name/author

# Each entry is (logical_role, [candidate names in priority order])
FILE_CANDIDATES = {
    "room_names": [
        "EAMON.ROOM NAMES",
        "EAMON.ROOM.NAMES",
        "ROOM NAMES",
    ],
    "rooms": [
        "EAMON.ROOMS",
        "EAMON.ROOM",
        "ROOMS",
    ],
    "descriptions": [
        "EAMON.DESC",
        "EAMON.NAME",          # used by some Brown adventures (e.g. Lair of the Minotaur)
        "EAMON.DESCRIPTIONS",
        "EAMON.DESCS",
        "DESC",
    ],
    "monsters": [
        "EAMON.MONSTERS",
        "EAMON.MONSTER",
        "MONSTERS",
    ],
    "artifacts": [
        "EAMON.ARTIFACTS",
        "EAMON.ARTIFACT",
        "ARTIFACTS",
    ],
}

# Files whose names match this pattern are likely the monsters file when the
# standard name is absent.  "EAMON ADVENTURE #2" is one known example.
ADVENTURE_FILE_RE = re.compile(r"^EAMON\s+ADVENTURE", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Eamon data parsers
# ---------------------------------------------------------------------------

def _strip_header(lines: list[str]) -> list[str]:
    """Strip leading lines that are purely numeric (Brown sequential file header)."""
    for i, line in enumerate(lines):
        if line.strip() and not re.match(r'^[\d\s]+$', line.strip()):
            return lines[i:]
    return lines


def parse_room_names(text: str) -> list[str]:
    """Return a list of room names (index 0 = room 1)."""
    names = []
    for line in _strip_header(text.splitlines()):
        line = line.strip()
        if line:
            names.append(line)
    return names


def parse_rooms(text: str) -> list[dict]:
    """
    EAMON.ROOMS has one line per room, with 6 comma-separated exit values:
        N,S,E,W,U,D
    where positive = destination room, 0 = no exit, negative = special.
    Returns list of exit dicts (index 0 = room 1).
    """
    exits_list = []
    for line in _strip_header(text.splitlines()):
        line = line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 6:
            parts += ["0"] * (6 - len(parts))
        def safe_int(s):
            try:
                return int(s)
            except ValueError:
                return 0
        exits_list.append({
            "north": safe_int(parts[0]),
            "south": safe_int(parts[1]),
            "east":  safe_int(parts[2]),
            "west":  safe_int(parts[3]),
            "up":    safe_int(parts[4]),
            "down":  safe_int(parts[5]),
        })
    return exits_list


def parse_descriptions(text: str) -> list[str]:
    """
    EAMON.DESC / EAMON.NAME: room descriptions separated by blank lines.
    Brown's sequential file format prefixes the file with a numeric header
    line (record count / length metadata).  We strip any leading lines that
    are purely numeric before parsing descriptions.
    Returns list of description strings (index 0 = room 1).
    """
    lines = text.splitlines()
    # Skip leading lines that are just numbers/whitespace (file header metadata)
    start = 0
    for i, line in enumerate(lines):
        if line.strip() and not re.match(r'^[\d\s]+$', line.strip()):
            start = i
            break
    lines = lines[start:]

    descs = []
    current = []
    for line in lines:
        stripped = line.strip()
        if stripped:
            current.append(stripped)
        else:
            if current:
                descs.append(" ".join(current))
                current = []
    if current:
        descs.append(" ".join(current))
    return descs


def parse_monsters(text: str) -> list[dict]:
    """
    EAMON.MONSTERS: each monster occupies two lines.
    Line 1: name
    Line 2: hardiness,agility,friendliness,courage,room,gold,weapon_artifact,armor,group_size,attack_percent,dice,sides
    (Not all adventures supply all fields; we default missing ones to sensible values.)
    """
    monsters = []
    lines = [l for l in _strip_header(text.splitlines()) if l.strip()]
    i = 0
    mid = 1
    while i < len(lines) - 1:
        name = lines[i].strip()
        stats_raw = lines[i + 1].strip()
        i += 2
        parts = [p.strip() for p in stats_raw.split(",")]

        def gi(idx, default=0):
            try:
                return int(parts[idx]) if idx < len(parts) else default
            except ValueError:
                return default

        monsters.append({
            "id":             mid,
            "name":           name,
            "hardiness":      gi(0, 12),
            "agility":        gi(1, 12),
            "friendliness":   gi(2, 0),
            "courage":        gi(3, 100),
            "room":           gi(4, 1),
            "gold":           gi(5, 0),
            "weaponArtifact": gi(6, -1),
            "armor":          gi(7, 0),
            "groupSize":      gi(8, 1),
            "attackPercent":  gi(9, 33),
            "dice":           gi(10, 1),
            "sides":          gi(11, 6),
        })
        mid += 1
    return monsters


def parse_artifacts(text: str) -> list[dict]:
    """
    EAMON.ARTIFACTS: each artifact occupies two lines.
    Line 1: name
    Line 2: value,type,room,weapon_type,dice,sides,odds,weight
    type codes (Brown original): 0=weapon, 1=magic, 2=treasure, 3-9=item
    weapon_type: numeric (1=Axe/Club, 3=Mace/Club, 5=Sword, etc.)
    odds: attack bonus/penalty (can be negative)
    weight: encumbrance (negative = container that adds capacity)
    """
    # Brown's type encoding -> Eamon 2K26 string
    TYPE_MAP = {
        0: "weapon",
        1: "magic",
        2: "treasure",
    }
    # Anything 3+ is a generic item in the player schema

    artifacts = []
    lines = [l for l in _strip_header(text.splitlines()) if l.strip()]
    i = 0
    aid = 1
    while i < len(lines) - 1:
        name = lines[i].strip()
        stats_raw = lines[i + 1].strip()
        i += 2
        parts = [p.strip() for p in stats_raw.split(",")]

        def gi(idx, default=0):
            try:
                return int(parts[idx]) if idx < len(parts) else default
            except ValueError:
                return default

        type_code   = gi(1, 2)
        weapon_code = gi(3, 0)
        is_weapon   = type_code in (0, 1)

        artifacts.append({
            "id":         aid,
            "name":       name,
            "value":      gi(0, 0),
            "type":       TYPE_MAP.get(type_code, "item"),
            "weight":     gi(7, 0),
            "room":       gi(2, 0),
            "odds":       gi(6, 0),
            "weaponType": weapon_code,
            "dice":       gi(4, 0),
            "sides":      gi(5, 0),
        })
        aid += 1
    return artifacts


# ---------------------------------------------------------------------------
# Adventure name extraction (best-effort from MAIN PGM or disk filename)
# ---------------------------------------------------------------------------

def _title_case(s: str) -> str:
    """Title-case a string, keeping articles and short prepositions lowercase."""
    LOWER = {"a", "an", "the", "of", "in", "at", "on", "to", "and", "or", "but", "for"}
    words = s.lower().split()
    return " ".join(
        w if (i > 0 and w in LOWER) else w.capitalize()
        for i, w in enumerate(words)
    )


# Files whose names are clearly NOT adventure titles
_NON_TITLE_NAMES = re.compile(
    r"^(EAMON[\. ]|MAIN\s|HELLO|LAST\s+UPDATE|PROGRAM|INIT)", re.IGNORECASE
)

def extract_adventure_name(image: bytes, entries: list[DosEntry],
                           disk_path: pathlib.Path) -> tuple[str, str]:
    """
    Extract the adventure name and author. Strategy in priority order:

    1. Scan the disk directory for a file entry whose name looks like an
       adventure title (long, mixed words, not a data/program filename).
       Brown often stored the title as a plain text file on the disk —
       e.g. "THE LAIR OF THE MINOTAUR".
    2. Scan REM statements in MAIN PGM (Applesoft BASIC).
    3. Fall back to the disk filename.

    Returns (name, author).
    """
    author = "Donald Brown"   # sensible default for the archive

    # --- Strategy 1: title file in directory ---
    # A title entry: not a known data/program filename, contains spaces or
    # looks like a multi-word phrase, longer than a typical filename token.
    name_from_dir = None
    for e in entries:
        n = e.name.strip()
        if _NON_TITLE_NAMES.match(n):
            continue
        # Must contain at least one space (multi-word) and be reasonably long
        if " " in n and len(n) > 8:
            # Prefer entries that start with "THE " or look like a title
            name_from_dir = _title_case(n)
            if n.upper().startswith("THE "):
                break   # strong match, stop here

    # --- Strategy 2: REM scan in MAIN PGM ---
    name_from_basic = None
    main_entry = next((e for e in entries if e.name.upper() == PROGRAM_FILE.upper()), None)
    if main_entry:
        raw = read_file_sectors(image, main_entry.track, main_entry.sector)
        text_runs = []
        i = 0
        while i < len(raw) - 1:
            if raw[i] == 0xB2:   # REM token
                j = i + 1
                run = []
                while j < len(raw) and raw[j] not in (0x00, 0x0D):
                    c = raw[j] & 0x7F
                    if 32 <= c < 127:
                        run.append(chr(c))
                    j += 1
                if run:
                    text_runs.append("".join(run).strip())
            i += 1

        for run in text_runs:
            if len(run) > 3 and not run.upper().startswith("EAMON"):
                name_from_basic = run
                break
        for run in text_runs:
            m = re.search(r"BY\s+(.+)", run, re.IGNORECASE)
            if m:
                author = m.group(1).strip().title()
                break

    # --- Strategy 3: disk filename ---
    name_from_file = _title_case(disk_path.stem.replace("-", " ").replace("_", " "))

    name = name_from_dir or name_from_basic or name_from_file
    return name, author


# ---------------------------------------------------------------------------
# Main conversion
# ---------------------------------------------------------------------------

def find_file(entries: list[DosEntry], name: str) -> Optional[DosEntry]:
    return next((e for e in entries if e.name.upper() == name.upper()), None)


def resolve_file(entries: list[DosEntry], role: str) -> Optional[DosEntry]:
    """
    Find the disk entry for a logical role by trying candidate names in priority
    order, then falling back to heuristic pattern matching for known edge cases.
    """
    for candidate in FILE_CANDIDATES[role]:
        entry = find_file(entries, candidate)
        if entry:
            return entry
    # Fallback: "EAMON ADVENTURE #N" is used for monster data on some disks
    if role == "monsters":
        for e in entries:
            if ADVENTURE_FILE_RE.match(e.name):
                return e
    return None


def convert(disk_path: pathlib.Path) -> dict:
    image = disk_path.read_bytes()

    if len(image) != DISK_BYTES:
        raise ValueError(
            f"Unexpected disk image size {len(image)} bytes "
            f"(expected {DISK_BYTES} for a standard DOS 3.3 image)."
        )

    # Auto-detect sector ordering before any disk reads
    global _USE_INTERLEAVE
    _USE_INTERLEAVE = detect_sector_order(image)
    if _USE_INTERLEAVE:
        print("  Note: physical-disk sector interleave detected")

    entries = parse_directory(image)

    # Resolve all required data files
    resolved = {role: resolve_file(entries, role) for role in FILE_CANDIDATES}
    missing  = [role for role, entry in resolved.items() if entry is None]

    if missing:
        file_names = sorted(e.name for e in entries)
        raise ValueError(
            f"This doesn't look like an Eamon adventure disk — "
            f"couldn't locate data for: {', '.join(missing)}\n"
            f"Files found on disk: {', '.join(file_names)}\n"
            f"If this is a valid Eamon adventure, please report the disk name "
            f"and the file listing above so the converter can be updated."
        )

    # Note any non-standard filenames actually used
    non_standard = {r: resolved[r].name for r in FILE_CANDIDATES
                    if resolved[r].name.upper() != FILE_CANDIDATES[r][0].upper()}
    if non_standard:
        print("  Note: non-standard file names resolved:")
        for role, name in non_standard.items():
            print(f"    {role:14s} -> {name}")

    # Read data files
    def read(role):
        return read_text_file(image, resolved[role])

    room_names_text  = read("room_names")
    rooms_text       = read("rooms")
    desc_text        = read("descriptions")
    monsters_text    = read("monsters")
    artifacts_text   = read("artifacts")

    # Parse
    names   = parse_room_names(room_names_text)
    exits   = parse_rooms(rooms_text)
    descs   = parse_descriptions(desc_text)
    monsters  = parse_monsters(monsters_text)
    artifacts = parse_artifacts(artifacts_text)

    # Reconcile lengths (descriptions and exits may be shorter than names in some adventures)
    n_rooms = len(names)
    while len(exits) < n_rooms:
        exits.append({"north":0,"south":0,"east":0,"west":0,"up":0,"down":0})
    while len(descs) < n_rooms:
        descs.append("")

    # Build room list
    rooms = []
    for i, name in enumerate(names):
        rooms.append({
            "id":          i + 1,
            "name":        name,
            "description": descs[i] if i < len(descs) else "",
            "exits":       exits[i],
        })

    # Infer start room (room 1) and exit room (last room, or room with no exits)
    start_room = 1
    exit_room  = n_rooms  # sensible default; Brown usually used the last room

    # Attempt to find a room whose name suggests an exit
    for r in rooms:
        if any(kw in r["name"].upper() for kw in ("EXIT", "MAIN HALL", "ENTRANCE")):
            exit_room = r["id"]
            break

    # Adventure metadata
    adv_name, author = extract_adventure_name(image, entries, disk_path)

    adventure = {
        "id":        re.sub(r"[^a-z0-9_]", "_", adv_name.lower()),
        "name":      adv_name,
        "author":    author,
        "version":   "2K26",
        "startRoom": start_room,
        "exitRoom":  0,
        "rooms":     rooms,
        "monsters":  monsters,
        "artifacts": artifacts,
    }

    return adventure


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def main():
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)

    if sys.argv[1] == "--diagnose":
        if len(sys.argv) < 3:
            print("Usage: python3 eamon_convert.py --diagnose <disk.dsk>")
            sys.exit(1)
        diagnose(pathlib.Path(sys.argv[2]))
        return

    disk_path = pathlib.Path(sys.argv[1])
    if not disk_path.exists():
        print(f"Error: file not found: {disk_path}", file=sys.stderr)
        sys.exit(1)

    try:
        adventure = convert(disk_path)
    except ValueError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    # Determine output path
    if len(sys.argv) >= 3:
        out_path = pathlib.Path(sys.argv[2])
    else:
        safe_name = re.sub(r"[^a-z0-9_]", "_", adventure["name"].lower())
        out_path = disk_path.parent / f"{safe_name}.json"

    json_text = json.dumps(adventure, indent=2, ensure_ascii=False)
    out_path.write_text(json_text, encoding="utf-8")

    # Summary
    print(f"✓  {adventure['name']}")
    print(f"   Author : {adventure['author']}")
    print(f"   Rooms  : {len(adventure['rooms'])}")
    print(f"   Monsters : {len(adventure['monsters'])}")
    print(f"   Artifacts: {len(adventure['artifacts'])}")
    print(f"   Start room: {adventure['startRoom']}  Exit room: {adventure['exitRoom']}")
    print(f"   → {out_path}")


if __name__ == "__main__":
    main()


# ---------------------------------------------------------------------------
# Diagnostic mode  (python3 eamon_convert.py --diagnose <disk.dsk>)
# ---------------------------------------------------------------------------

def diagnose(disk_path: pathlib.Path) -> None:
    """Dump raw content of every Eamon data file found on the disk."""
    image = disk_path.read_bytes()
    global _USE_INTERLEAVE
    _USE_INTERLEAVE = detect_sector_order(image)
    print(f"Disk: {disk_path.name}")
    print(f"Size: {len(image)} bytes  |  Sector order: {'interleaved' if _USE_INTERLEAVE else 'linear'}")
    print()

    entries = parse_directory(image)
    print(f"Directory ({len(entries)} files):")
    for e in entries:
        print(f"  T{e.track:02d}/S{e.sector:02d}  {e.sector_count:3d} sectors  {e.name!r}")
    print()

    roles = list(FILE_CANDIDATES.keys())
    for role in roles:
        entry = resolve_file(entries, role)
        if entry is None:
            print(f"[{role}] NOT FOUND")
            continue
        print(f"[{role}] -> {entry.name!r}  (T{entry.track}/S{entry.sector})")
        try:
            raw = read_file_sectors(image, entry.track, entry.sector)
            print(f"  Raw bytes (first 128): {raw[:128].hex()}")
            # Show as high-bit ASCII
            printable = []
            for b in raw[:512]:
                if b == 0x00:
                    printable.append("<EOF>")
                    break
                c = b & 0x7F
                printable.append(chr(c) if 32 <= c < 127 else f"\\x{b:02x}")
            print(f"  Text preview: {''.join(printable)[:200]!r}")
        except Exception as ex:
            print(f"  ERROR reading: {ex}")
        print()
