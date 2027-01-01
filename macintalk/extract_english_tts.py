#!/usr/bin/env python3
"""Extract MacinTalk 2, MacinTalk 3 and MacinTalk Pro (English) from Apple's
free "English Text-to-Speech 1.5" floppy set (PlainTalk 1.5, five self-mounting
.smi.bin images) into outspoken-speech's data layout.

outspoken-speech's own extractor only carves the Mexican Spanish set from
floppies; this reuses its smi/tome/InstaCompOne decoders and its plan()/run()
layout writer, adding data-fork decoding (MacinTalk Pro's 573 KB lexicon).

usage: extract_english_tts.py <outspoken addon/synthDrivers/_outspoken dir>
                              <any one of the 5 .smi.bin files> <out dir>
"""
import struct
import sys

sys.path.insert(0, sys.argv[1])
import ospextract  # noqa: E402
import smi  # noqa: E402
import _machfs as machfs  # noqa: E402

WANT_CREATORS = {"mtk2", "mtk3", "gala"}
WANT_TYPES = {"thng", "ttvf"}


def sections(tome):
    count = struct.unpack_from(">I", tome, 28)[0]
    for i in range(count):
        b = 36 + i * 128
        nlen = tome[b + 6]
        name = tome[b + 7:b + 7 + nlen].decode("mac-roman", "replace")
        ftype, creator = struct.unpack_from(">4s4s", tome, b + 38)
        # data fork triple at +60, a checksum at +72, resource triple at +76
        dsz, doff, _dc, _ck, rsz, roff, _rc = struct.unpack_from(">7I", tome, b + 60)
        yield {"name": name, "type": ftype.decode("mac-roman"),
               "creator": creator.decode("mac-roman"),
               "dsize": dsz, "doff": doff, "rsize": rsz, "roff": roff}


def main():
    src, out = sys.argv[2], sys.argv[3]
    fset = ospextract.floppy_set(src)
    if fset is None:
        sys.exit("not a self-mounting floppy")
    missing = [d for d in range(1, fset["count"] + 1) if d not in fset["found"]]
    if missing:
        sys.exit("missing floppies: %s" % missing)
    pieces = {}
    for d in range(1, fset["count"] + 1):
        vol = smi.mount(fset["found"][d][1])
        for _parts, obj in vol.iter_paths():
            if isinstance(obj, machfs.Folder) or len(obj.data) < 36:
                continue
            if struct.unpack_from(">I", obj.data, 0)[0] != smi._TOME_MAGIC:
                continue
            for s in sections(obj.data):
                if s["type"] in WANT_TYPES and s["creator"] in WANT_CREATORS:
                    pieces.setdefault((s["name"], s["type"], s["creator"]),
                                      []).append((obj.data, s))
    files = {}
    for (name, ftype, creator), plist in pieces.items():
        rparts = [smi._decode(t, s["roff"], s["rsize"]) for t, s in plist if s["rsize"]]
        dparts = [smi._decode(t, s["doff"], s["dsize"]) for t, s in plist if s["dsize"]]
        if len(rparts) > 1:
            heads = [p for p in rparts if smi._is_head(p)]
            tails = [p for p in rparts if not smi._is_head(p)]
            if len(heads) != 1:
                sys.exit("%s: cannot order %d resource pieces" % (name, len(rparts)))
            rsrc_fork = heads[0] + b"".join(tails)
            if len(rsrc_fork) != smi._is_head(heads[0]):
                sys.exit("%s: assembled fork size mismatch" % name)
        else:
            rsrc_fork = rparts[0] if rparts else b""
        if len(dparts) > 1:
            sys.exit("%s: split data fork not supported" % name)
        data_fork = dparts[0] if dparts else b""
        path = name if ftype == "thng" else "Voices/" + name
        files[path] = (data_fork, rsrc_fork, creator)
        print("  carved %-14s %s/%s rsrc=%d data=%d"
              % (name, ftype, creator, len(rsrc_fork), len(data_fork)))
    jobs, skipped = ospextract.plan(files)
    total = ospextract.run(jobs, out)
    print("%d resources written, %d skipped" % (total, len(skipped)))
    ospextract.report_ready(out)


if __name__ == "__main__":
    main()
