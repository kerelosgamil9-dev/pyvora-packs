#!/usr/bin/env python3
"""Adds (or replaces) one language pack in packs.json - the list the Pyvora app shows in "Languages".

  registry.py --registry packs.json --entry out/cpp-entry.json --repo OWNER/pyvora-packs --tag cpp-<id>

The entry comes from the pack builder (id, name, desc, version, size, sha256, file, ...). The download url is built here:
https://github.com/OWNER/REPO/releases/download/TAG/FILE
"""
import argparse, json, os


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--registry", required=True)
    ap.add_argument("--entry", required=True)
    ap.add_argument("--repo", required=True)
    ap.add_argument("--tag", required=True)
    a = ap.parse_args()
    reg = {"schema": 1, "packs": []}
    if os.path.isfile(a.registry):
        with open(a.registry, encoding="utf-8") as f:
            reg = json.load(f)
    with open(a.entry, encoding="utf-8") as f:
        data = json.load(f)
    new = data if isinstance(data, list) else [data]          # a builder may write one entry or a list of them
    for e in new:
        e["url"] = "https://github.com/%s/releases/download/%s/%s" % (a.repo, a.tag, e.pop("file"))
    ids = {e["id"] for e in new}
    reg["schema"] = 1
    reg["packs"] = sorted([p for p in reg.get("packs", []) if p.get("id") not in ids] + new, key=lambda p: p["id"])
    with open(a.registry, "w", encoding="utf-8") as f:
        json.dump(reg, f, indent=1, ensure_ascii=False)
        f.write("\n")
    print("packs.json now lists:", ", ".join(p["id"] for p in reg["packs"]))


if __name__ == "__main__":
    main()
