#!/usr/bin/env python3
"""
Builds the C++ LIBRARY packs for Pyvora: one small zip per library listed in cxx_libs.json.

  build_cxx_libs.py --out OUT [--work WORK] [--only fmt eigen] [--update-hashes] [--local NAME=TARBALL ...]

Each pack (id cpplib-<name>) is a zip with
    include/...        only the headers the library needs (see "copy" in the catalog)
    licenses/...       the license files of the source
    manifest.json      {kind: cpplib, include, provides, defines, link_libs, ...}   (read by the app: CppBuilder)
and nothing else. Header-only libraries need no compiler, so nothing here depends on the NDK.

Output (in --out):
  cpplib-<name>.zip           one per library
  cpplib-entries.json         list of registry entries (registry.py puts them into packs.json)
  pack_id.txt                 short id of this build (release tag = cpplibs-<id>)
  .complete

Security / reproducibility: the source tarball is downloaded from a FIXED release tag and checked against "sha256" of the
catalog. A null hash fails the build unless --update-hashes is given (it then writes the hashes into the catalog, to be committed).
Zips are written with fixed timestamps and sorted names, so the same source always gives the same pack and the same sha256.
"""
import argparse, hashlib, io, json, os, shutil, sys, tarfile, urllib.request, zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
CATALOG = os.path.join(HERE, "cxx_libs.json")
FORMAT = 1
FIXED_TIME = (2020, 1, 1, 0, 0, 0)
LICENSE_NAMES = ("license", "licence", "copying", "copyright", "notice", "authors")


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def download(url, dest):
    req = urllib.request.Request(url, headers={"User-Agent": "pyvora-packs"})
    with urllib.request.urlopen(req, timeout=120) as r, open(dest, "wb") as f:
        shutil.copyfileobj(r, f)


def safe_extract(tar, dest):
    base = os.path.realpath(dest) + os.sep
    for m in tar.getmembers():
        if m.issym() or m.islnk() or m.isdev():
            continue                                        # headers are plain files; links could point outside
        target = os.path.realpath(os.path.join(dest, m.name))
        if target != base.rstrip(os.sep) and not target.startswith(base):
            raise SystemExit("unsafe path in tarball: " + m.name)
        tar.extract(m, dest)


def unpack(tarball, dest, strip):
    os.makedirs(dest, exist_ok=True)
    with tarfile.open(tarball) as t:
        safe_extract(t, dest)
    root = dest
    for _ in range(strip):
        subs = [d for d in os.listdir(root) if os.path.isdir(os.path.join(root, d))]
        if len(subs) != 1:
            raise SystemExit("expected one top folder in %s, found %s" % (tarball, subs))
        root = os.path.join(root, subs[0])
    return root


def collect(src_root, lib):
    """returns {zip path: bytes} for the files the pack contains"""
    files = {}
    for frm, to in lib["copy"]:
        p = os.path.join(src_root, frm)
        if os.path.isfile(p):
            items = [(p, to)]
        elif os.path.isdir(p):
            items = []
            for d, _, names in os.walk(p):
                for n in names:
                    full = os.path.join(d, n)
                    rel = os.path.relpath(full, p)
                    items.append((full, os.path.normpath(os.path.join(to, rel))))
        else:
            raise SystemExit("%s: '%s' is not in the source (layout changed?)" % (lib["name"], frm))
        for full, rel in items:
            if os.path.islink(full):
                continue
            with open(full, "rb") as f:
                files["include/" + rel.replace(os.sep, "/")] = f.read()
    for n in sorted(os.listdir(src_root)):
        if n.lower().startswith(LICENSE_NAMES) and os.path.isfile(os.path.join(src_root, n)):
            with open(os.path.join(src_root, n), "rb") as f:
                files["licenses/" + n] = f.read()
    if not any(k.startswith("include/") for k in files):
        raise SystemExit(lib["name"] + ": no headers collected")
    return files


def check_provides(files, lib):
    """every 'provides' entry must really exist in the pack, or the app would look for the wrong thing"""
    for p in lib["provides"]:
        ok = any(k == "include/" + p or (p.endswith("/") and k.startswith("include/" + p)) for k in files)
        if not ok:
            raise SystemExit("%s: provides '%s' but the pack has no such header" % (lib["name"], p))


def write_zip(path, files):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for name in sorted(files):
            zi = zipfile.ZipInfo(name, FIXED_TIME)
            zi.compress_type = zipfile.ZIP_DEFLATED
            zi.external_attr = 0o644 << 16
            z.writestr(zi, files[name])


def content_hash(files):
    h = hashlib.sha256()
    for n in sorted(files):
        h.update(n.encode()); h.update(b"\0"); h.update(files[n]); h.update(b"\0")
    return h.hexdigest()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--work", default=os.path.join(os.environ.get("TMPDIR", "/tmp"), "cxxlibs-work"))
    ap.add_argument("--only", nargs="*", help="build just these libraries")
    ap.add_argument("--update-hashes", action="store_true", help="write missing/changed sha256 values into the catalog")
    ap.add_argument("--local", nargs="*", default=[], metavar="NAME=TARBALL", help="use a tarball from disk (offline tests)")
    a = ap.parse_args()

    with open(CATALOG, encoding="utf-8") as f:
        catalog = json.load(f)
    local = dict(x.split("=", 1) for x in a.local)
    libs = [l for l in catalog["libs"] if not a.only or l["name"] in a.only]
    if not libs:
        raise SystemExit("nothing to build")

    shutil.rmtree(a.out, ignore_errors=True)
    os.makedirs(a.out)
    os.makedirs(a.work, exist_ok=True)
    entries, ids, changed = [], [], False

    for lib in libs:
        name = lib["name"]
        print("== %s %s" % (name, lib["version"]), flush=True)
        tb = local.get(name) or os.path.join(a.work, name + "-" + lib["version"] + ".tar.gz")
        if name not in local and not os.path.isfile(tb):
            print("   downloading", lib["url"], flush=True)
            download(lib["url"], tb)
        got = sha256_file(tb)
        if lib.get("sha256") and lib["sha256"] != got:
            raise SystemExit("%s: sha256 mismatch\n  catalog: %s\n  got:     %s\n(the tarball changed or the catalog is wrong)" % (name, lib["sha256"], got))
        if not lib.get("sha256"):
            if not a.update_hashes:
                raise SystemExit("%s: no sha256 pinned in the catalog (got %s). Run with --update-hashes and commit cxx_libs.json." % (name, got))
            lib["sha256"] = got
            changed = True
            print("   pinned sha256", got)

        src_dir = os.path.join(a.work, "src-" + name)
        shutil.rmtree(src_dir, ignore_errors=True)
        root = unpack(tb, src_dir, lib.get("strip", 1))
        files = collect(root, lib)
        check_provides(files, lib)

        manifest = {
            "kind": "cpplib", "id": "cpplib-" + name, "name": name, "title": lib["title"], "lib_version": lib["version"],
            "include": "include", "provides": lib["provides"], "defines": lib.get("defines", []),
            "link_libs": lib.get("link_libs", []), "license": lib.get("license", ""), "source": lib["url"],
        }
        files["manifest.json"] = (json.dumps(manifest, indent=1, sort_keys=True) + "\n").encode()
        ch = content_hash(files)[:12]
        zpath = os.path.join(a.out, "cpplib-%s.zip" % name)
        write_zip(zpath, files)
        size = os.path.getsize(zpath)
        unpacked = sum(len(v) for v in files.values())
        entries.append({
            "id": "cpplib-" + name, "kind": "cpplib", "name": lib["title"] + " (C++)",
            "desc": lib["desc"] + " [" + lib.get("license", "") + "]",
            "version": "%s-%s" % (lib["version"], ch), "format": FORMAT, "abi": "any",
            "provides": lib["provides"], "requires": ["cpp"],
            "size": size, "sha256": sha256_file(zpath), "install_mb": max(1, -(-unpacked // 1048576)),
            "file": os.path.basename(zpath),
        })
        ids.append(entries[-1]["version"])
        print("   %d files, %d KB zip" % (len(files), size // 1024), flush=True)

    if changed:
        with open(CATALOG, "w", encoding="utf-8") as f:
            json.dump(catalog, f, indent=1, ensure_ascii=False)
            f.write("\n")
        print("catalog updated with pinned hashes: commit cxx_libs.json")

    with open(os.path.join(a.out, "cpplib-entries.json"), "w", encoding="utf-8") as f:
        json.dump(entries, f, indent=1, ensure_ascii=False)
    pid = hashlib.sha256("|".join(sorted(ids)).encode()).hexdigest()[:12]
    with open(os.path.join(a.out, "pack_id.txt"), "w") as f:
        f.write(pid)
    open(os.path.join(a.out, ".complete"), "w").close()
    print("OK:", len(entries), "library packs, build id", pid)


if __name__ == "__main__":
    main()
