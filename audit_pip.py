#!/usr/bin/env python3
"""
Ground truth: ask the REAL pip resolver, with exactly the flags the Pyvora app uses, whether each library can be installed.

audit_libs.py follows dependencies with its own (simpler) logic and sometimes says "blocked" where pip would simply pick an
older version. This one runs   pip install --dry-run ...   for every library, like the app does on the phone:
  Python 3.11 (cp311), Android arm64 (android_16..24_arm64_v8a), wheels only, PyPI + the Android repository.

For libraries that fail it also looks into the Android repository and says what it HAS (other Python versions, older versions),
which tells us what we would have to build ourselves.

Usage:  audit_pip.py --out report [--extra "name1 name2"] [--jobs 8]
"""
import argparse, json, os, re, subprocess, sys, tempfile, time
from concurrent.futures import ThreadPoolExecutor
from packaging.utils import canonicalize_name, parse_wheel_filename, InvalidWheelFilename

import audit_libs as A

PIP = os.environ.get("PIP_CMD", "").split() or [sys.executable, "-m", "pip"]
CHAQ = A.CHAQUOPY


PYV = "3.11"      # set by --py


def pip_cmd(name, report):
    c = PIP + ["install", "--dry-run", "--ignore-installed", "--quiet", "--no-input", "--disable-pip-version-check",
               "--target", tempfile.mkdtemp(prefix="pvt_"), "--only-binary=:all:", "--implementation", "cp", "--python-version", PYV,
               "--abi", "cp" + PYV.replace(".", ""), "--extra-index-url", CHAQ, "--report", report]
    for api in range(16, 25):
        c += ["--platform", "android_%d_arm64_v8a" % api]
    return c + [name]


def run_pip(name):
    rep = tempfile.mktemp(suffix=".json")
    t0 = time.time()
    try:
        p = subprocess.run(pip_cmd(name, rep), capture_output=True, text=True, timeout=300)
        out, rc = (p.stderr or "") + (p.stdout or ""), p.returncode
    except subprocess.TimeoutExpired:
        out, rc = "pip did not finish in 5 minutes", 124
    ver, n = "", 0
    if rc == 0 and os.path.isfile(rep):
        try:
            inst = json.load(open(rep)).get("install", [])
            n = len(inst)
            for i in inst:
                if canonicalize_name(i["metadata"]["name"]) == canonicalize_name(name):
                    ver = i["metadata"]["version"]
        except Exception:
            pass
    return rc, out, ver, n, time.time() - t0


def reason(out):
    lines = [l.strip() for l in out.splitlines() if l.strip().startswith(("ERROR:", "The conflict", "Because", "And because", "ResolutionImpossible"))]
    txt = " | ".join(l.replace("ERROR: ", "") for l in lines if "pip's dependency resolver" not in l)
    return (txt or out.strip().splitlines()[-1] if out.strip() else "unknown")[:260]


def chaq_summary(name):
    """what the Android repository has for this project: '1.8.1 (cp38-cp310), 1.11 (cp311 x86_64 only)' ..."""
    c = canonicalize_name(name)
    if c not in A.chaq_names():
        return "not in the Android repository"
    raw = A.NET.get("%s/%s/" % (CHAQ, c)) or b""
    seen = {}
    for fn in set(re.findall(r'>([^<>]+\.whl)<', raw.decode("utf-8", "replace"))):
        try:
            _, ver, _, tags = parse_wheel_filename(fn)
        except InvalidWheelFilename:
            continue
        for t in tags:
            if "arm64_v8a" in t.platform:
                seen.setdefault(str(ver), set()).add(t.interpreter)
    if not seen:
        return "in the Android repository, but no arm64 wheel"
    vs = sorted(seen, key=lambda v: __import__("packaging.version", fromlist=["Version"]).Version(v), reverse=True)[:3]
    return "Android repository has: " + ", ".join("%s (%s)" % (v, "/".join(sorted(seen[v]))) for v in vs)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--extra", default="")
    ap.add_argument("--jobs", type=int, default=8)
    ap.add_argument("--py", default="3.11", help="Python version of the app: 3.10, 3.11, 3.12 ...")
    a = ap.parse_args()
    global PYV
    PYV = a.py
    cats = {k: v.split() for k, v in A.WISH.items()}
    if a.extra.strip():
        cats["Your list"] = a.extra.replace(",", " ").split()
    todo = []
    rows = []
    for cat, names in cats.items():
        for n in names:
            c = canonicalize_name(n)
            if c in A.IMPOSSIBLE:
                rows.append(dict(cat=cat, name=n, status="impossible", how="", version="", why=A.IMPOSSIBLE[c]))
            elif c in A.BUNDLED:
                rows.append(dict(cat=cat, name=n, status="builtin", how="built in", version="", why=A.BUNDLED[c]))
            else:
                todo.append((cat, n))
    A.chaq_names()

    def work(item):
        cat, n = item
        rc, out, ver, cnt, dt = run_pip(n)
        if rc == 0:
            r = dict(cat=cat, name=n, status="ok", how="pip resolver", version=ver, why="%d packages" % cnt)
        else:
            r = dict(cat=cat, name=n, status="blocked", how="", version="", why=reason(out), chaq=chaq_summary(n))
            m = re.findall(r"No matching distribution found for ([A-Za-z0-9][A-Za-z0-9._\-]*)", out)
            if m and canonicalize_name(m[-1]) != canonicalize_name(n):
                r["culprit"] = m[-1]
                r["chaq_culprit"] = chaq_summary(m[-1])
        print("%-26s %-8s %.0fs" % (n, r["status"], dt), file=sys.stderr, flush=True)
        return r

    with ThreadPoolExecutor(a.jobs) as ex:
        rows += list(ex.map(work, todo))

    cnt = {}
    for r in rows:
        cnt[r["status"]] = cnt.get(r["status"], 0) + 1
    L = ["# Python %s libraries on Pyvora: answer of the real pip resolver" % PYV, "",
         "✅ %d install · 🟦 %d built in · ❌ %d fail · ⛔ %d impossible on a phone" % (cnt.get("ok", 0), cnt.get("builtin", 0), cnt.get("blocked", 0), cnt.get("impossible", 0)), "",
         "## ❌ Cannot be installed", "", "| Library | What the Android repository has | Why |", "|---|---|---|"]
    for r in rows:
        if r["status"] == "blocked":
            extra = r.get("chaq", "")
            if r.get("culprit"):
                extra += " · missing: %s → %s" % (r["culprit"], r.get("chaq_culprit", ""))
            L.append("| %s | %s | %s |" % (r["name"], extra.replace("|", "/"), r["why"].replace("|", "/")[:200]))
    L += ["", "## ✅ Install fine", "", ", ".join("%s %s" % (r["name"], r["version"]) for r in rows if r["status"] == "ok"), "",
          "## ⛔ Not possible on a phone", "", ", ".join(r["name"] for r in rows if r["status"] == "impossible")]
    os.makedirs(a.out, exist_ok=True)
    open(os.path.join(a.out, "libs-pip-report-%s.md" % PYV), "w", encoding="utf-8").write("\n".join(L) + "\n")
    json.dump({"schema": 1, "python": PYV, "libs": {canonicalize_name(r["name"]): {k: r.get(k, "") for k in ("status", "version", "why", "chaq")} for r in rows}},
              open(os.path.join(a.out, "libs-pip-%s.json" % PYV), "w"), indent=1, ensure_ascii=False)
    print("\n".join(L))


if __name__ == "__main__":
    main()
