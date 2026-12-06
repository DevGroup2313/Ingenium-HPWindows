#!/usr/bin/env python3
# NO LICENCE IS GRANTED. See LICENCE.txt.
#
# 8.38: the copy with the models, for a computer without internet, carries the first built-in model alone (Velox); each
# other one (Scriba) is moved out of it, to be published beside it as a file of its own, with its licence. Her choice of
# 6 December 2026: with both inside, the copy was over GitHub's limit of 2 GiB for one file (8.37: 2,149,677,956 bytes on
# a Mac even without the folder search). In the app, Models, Add a model takes such a file in, and a file of the lineup's
# own name is known as that model (lineupKeyOfRec in the page).
#   python3 tools/models_apart.py <the copy's models folder> <folder for the files set apart>
# builtin.json in the copy is written again to list only the model it keeps; one line for the build's summary is printed.
import json
import os
import shutil
import sys


def main():
    models_dir, apart = sys.argv[1], sys.argv[2]
    mj = os.path.join(models_dir, "builtin.json")
    if not os.path.isfile(mj):
        print("* The copy with the models: no built-in models, so nothing is set apart")
        return
    with open(mj, encoding="utf-8") as fh:
        meta = json.load(fh)
    models = meta.get("models") if isinstance(meta.get("models"), list) else []
    if len(models) < 2:
        print("* The copy with the models carries its one built-in model; nothing is set apart")
        return
    os.makedirs(apart, exist_ok=True)
    keep, rest = models[:1], models[1:]
    kept_files = {keep[0].get("file", ""), keep[0].get("licence", "")}
    for m in rest:
        name = os.path.basename(str(m.get("file") or ""))
        src = os.path.join(models_dir, name)
        if not name or not os.path.isfile(src):
            raise SystemExit("models_apart: %s is not in the copy's models folder" % name)
        if m.get("size") and os.path.getsize(src) != int(m["size"]):
            raise SystemExit("models_apart: %s is %d bytes, %s expected" % (name, os.path.getsize(src), m["size"]))
        shutil.move(src, os.path.join(apart, name))
        lic = os.path.basename(str(m.get("licence") or ""))
        if lic and os.path.isfile(os.path.join(models_dir, lic)):
            shutil.copyfile(os.path.join(models_dir, lic), os.path.join(apart, lic))
            if lic not in kept_files:
                os.remove(os.path.join(models_dir, lic))
    meta["models"] = keep
    with open(mj, "w", encoding="utf-8") as fh:
        json.dump(meta, fh, indent=1)
    print("* The copy with the models carries %s; set apart, to be published beside it: %s" % (
        keep[0].get("name", keep[0].get("file", "")),
        ", ".join("%s (%s, %s bytes)" % (m.get("name", ""), m.get("file", ""), "{:,}".format(int(m.get("size") or 0))) for m in rest)))


if __name__ == "__main__":
    main()
