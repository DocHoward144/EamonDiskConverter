# eamon-convert

Convert vintage Apple ][ Eamon adventure disks into modern JSON that the [Eamon2K26](https://github.com/DocHoward144) runtime and [Dungeon Designer Diskette](https://github.com/DocHoward144/DungeonDesignerDiskette) can read directly.

A bridge across forty-some years: feed it a `.dsk` image from the Eamon community archives (or your own preserved floppies), get back a clean JSON adventure file on the other side.

## What it does

`eamon_convert.py` reads a standard 143,360-byte DOS 3.3 disk image and extracts the adventure's rooms, exits, descriptions, monsters, and artifacts into a single JSON file matching the `ExportableAdventure` schema used by the 2K26 ecosystem.

Under the hood it handles quite a bit of vintage-disk archaeology:

- **DOS 3.3 filesystem decode** — parses the VTOC at track 17, walks the catalog, follows track/sector lists, and reassembles files from their sector chains.
- **Sector order auto-detection** — modern `.dsk` images from AppleWin, CiderPress, and the Eamon wiki store sectors linearly, while physical-disk images use 2:1 interleave. The tool sniffs the VTOC under both schemes and picks whichever looks valid.
- **Text file reconstruction** — DOS 3.3 text files use high-bit ASCII with `0x0D` line endings and sector-level sequential-access metadata that needs to be stripped.
- **Filename resolution across adventures** — Don Brown and the community authors didn't always agree on filenames. `EAMON.DESC`, `EAMON.NAME`, `EAMON.DESCRIPTIONS`, and `DESC` all show up in the wild; the tool tries a priority list of candidates for each logical role and falls back to pattern matching (e.g., `EAMON ADVENTURE #N` for monster data on some disks).
- **Sequential-file header stripping** — Applesoft's sequential-write format prefixes data files with numeric headers that aren't content; those get skipped before parsing.
- **Metadata extraction** — attempts to recover the adventure name and author from the directory listing, the BASIC `MAIN PGM`, or the filename, in that order.

Output slots straight into Dungeon Designer Diskette for editing or straight into Eamon2K26 for play.

## Requirements

- Python 3.10 or later (uses `list[X]` / `X | None` syntax from PEP 604)
- No third-party dependencies — pure standard library

## Usage

```bash
python3 eamon_convert.py adventure.dsk
```

Writes `adventure_name.json` next to the disk image, using the adventure's own name for the file.

Or specify an output path:

```bash
python3 eamon_convert.py adventure.dsk my_output.json
```

### Diagnostic mode

When a disk doesn't convert cleanly — maybe a non-standard adventure, a weird filename, or a damaged image — diagnostic mode dumps the catalog and raw previews of every data file it finds:

```bash
python3 eamon_convert.py --diagnose adventure.dsk
```

## Sample output

```
✓  The Beginners Cave
   Author : Donald Brown
   Rooms  : 24
   Monsters : 12
   Artifacts: 31
   Start room: 1  Exit room: 0
   → the_beginners_cave.json
```

## What it doesn't do (yet)

- **Monster & artifact logic** — the converter pulls stats and locations, but Eamon's adventure-specific game logic lives in the Applesoft BASIC code of each `MAIN PGM`. Scripted encounters, locked doors, special triggers, and puzzles need to be re-implemented in Eamon2K26 terms by hand. That's by design; the goal here is to recover the *content*, not to transpile forty-year-old BASIC.
- **Effects file** — room and monster flavor text that appears on trigger events (the `EAMON.EFFECTS` file on some disks) isn't yet parsed.
- **ProDOS or 800K disk images** — DOS 3.3 only. If you have a ProDOS-formatted Eamon disk, the format detection will reject it and you'll need to re-image it to DOS 3.3 first (CiderPress can do this).

## A note on disk images

This repo's `.gitignore` excludes `*.dsk`, `*.do`, and `*.po` by default. Eamon adventures exist in a mix of freeware (Don Brown's originals) and community works of varying copyright status — if you want to commit a specific image for testing, use `git add -f`, but know what you're committing.

The Eamon Adventurer's Guild maintains a community archive that's the best place to find legitimate images of the classic adventures.

## License

MIT — see [LICENSE](LICENSE).

## Credits

Written by Marv Howard. Built on forty-plus years of Eamon history starting with Donald Brown's 1980 original, and on the community's preservation work documenting DOS 3.3 internals and the Eamon data-file formats.
