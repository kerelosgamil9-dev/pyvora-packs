#!/usr/bin/env python3
"""Compares the answers of audit_pip.py for several Python versions: which version gives the app the most libraries?
Usage: compare_pythons.py DIR   (DIR holds libs-pip-3.10.json, libs-pip-3.11.json, ...)"""
import glob, json, os, re, sys

KEY = "numpy pandas matplotlib pillow scipy scikit-learn scikit-image statsmodels opencv-python spacy gensim pyzmq shapely ujson orjson msgpack " \
      "pydantic fastapi flask django requests aiohttp lxml cryptography bcrypt pymongo sqlalchemy yt-dlp telethon sympy nltk networkx seaborn plotly " \
      "openpyxl pymupdf pypdf tensorflow torch onnxruntime".split()


def main(d):
    data = {}
    for f in sorted(glob.glob(os.path.join(d, "libs-pip-*.json"))):
        v = re.search(r"libs-pip-([\d.]+)\.json", f).group(1)
        data[v] = json.load(open(f))["libs"]
    vers = sorted(data, key=lambda x: [int(p) for p in x.split(".")])
    ok = {v: {n for n, x in data[v].items() if x["status"] in ("ok", "builtin")} for v in vers}
    allnames = sorted(set().union(*[set(data[v]) for v in vers]))
    L = ["# Which Python version gives the app the most libraries?", "", "| Python | installable | not installable |", "|---|---|---|"]
    for v in vers:
        bad = [n for n, x in data[v].items() if x["status"] == "blocked"]
        L.append("| %s | **%d** | %d |" % (v, len(ok[v]), len(bad)))
    best = max(vers, key=lambda v: len(ok[v]))
    L += ["", "Best: **Python %s**" % best, "", "## The important libraries", "", "| Library | " + " | ".join(vers) + " |", "|---|" + "---|" * len(vers)]
    for n in KEY:
        if n in allnames:
            L.append("| %s | %s |" % (n, " | ".join("✅" if n in ok[v] else ("⛔" if data[v].get(n, {}).get("status") == "impossible" else "❌") for v in vers)))
    L += ["", "## Libraries that install on some versions only", ""]
    for n in allnames:
        s = [v for v in vers if n in ok[v]]
        if 0 < len(s) < len(vers):
            L.append("- **%s**: %s" % (n, ", ".join(s)))
    print("\n".join(L))


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else ".")
