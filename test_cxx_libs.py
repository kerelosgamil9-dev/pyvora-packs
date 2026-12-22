#!/usr/bin/env python3
"""Self test of the library packs: each pack is unzipped, its manifest is read the way the app reads it (include dir + defines),
and the library's test program from cxx_libs.json is compiled, linked and run with the host clang++ (C++20).
It proves the pack has every header it needs. It does not prove the Android build (the app's own flags are the same -isystem / -D).

  test_cxx_libs.py --packs DIR [--cxx clang++]
"""
import argparse, json, os, subprocess, sys, tempfile, zipfile

HERE = os.path.dirname(os.path.abspath(__file__))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--packs", required=True)
    ap.add_argument("--cxx", default=os.environ.get("CXX", "clang++"))
    a = ap.parse_args()
    catalog = {l["name"]: l for l in json.load(open(os.path.join(HERE, "cxx_libs.json"), encoding="utf-8"))["libs"]}
    entries = json.load(open(os.path.join(a.packs, "cpplib-entries.json"), encoding="utf-8"))
    bad = []
    for e in entries:
        name = e["id"][len("cpplib-"):]
        with tempfile.TemporaryDirectory() as td:
            with zipfile.ZipFile(os.path.join(a.packs, e["file"])) as z:
                z.extractall(td)
            m = json.load(open(os.path.join(td, "manifest.json"), encoding="utf-8"))
            src = os.path.join(td, "t.cpp")
            open(src, "w").write(catalog[name]["test"] + "\n")
            cmd = [a.cxx, "-std=gnu++20", "-isystem", os.path.join(td, m["include"])] + ["-D" + d for d in m["defines"]] \
                  + [src, "-o", os.path.join(td, "t")]
            r = subprocess.run(cmd, capture_output=True, text=True)
            if r.returncode == 0:
                r = subprocess.run([os.path.join(td, "t")], capture_output=True, text=True)
            ok = r.returncode == 0
            print(("PASS " if ok else "FAIL ") + name)
            if not ok:
                text = (r.stderr or r.stdout)
                lines = [l for l in text.splitlines() if "error" in l or "Error" in l]
                print("  first errors:\n  " + "\n  ".join(l[:400] for l in lines[:12]))   # the FIRST errors matter, the end is only macro noise
                print("  command: " + " ".join(cmd[:6]) + " ...")
                bad.append(name)
    if bad:
        raise SystemExit("failed: " + ", ".join(bad))
    print("all %d libraries compile and run" % len(entries))


if __name__ == "__main__":
    main()
