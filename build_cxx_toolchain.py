#!/usr/bin/env python3
"""
Builds the C / C++ LANGUAGE PACK for Pyvora (arm64): ONE zip the app downloads when the user asks for C++.

  host programs : clang + lld built for Android/aarch64 (taken from the Termux package repository)
  target files  : Android NDK sysroot (bionic + libc++ headers, crt files, stub libs, libc++ static, compiler-rt)

Output (in --out):
  cpp-arm64.zip     bin/clang  bin/ld.lld  lib/*.so  sysroot/  res/  inc/  rt/pvrt.o  manifest.json
  cpp-entry.json    the registry entry (id, version, size, sha256, ...) - registry.py puts it into packs.json
  pack_id.txt       short id of this build
  .complete

Everything that can be checked on the CI machine IS checked (the NDK clang is used as a stand-in to
compile + link a real C++ program with exactly the flags the app uses).
"""
import argparse, gzip, hashlib, json, lzma, os, re, shutil, subprocess, sys, time, urllib.request, zipfile

REPOS = os.environ.get(
    "CXX_REPOS",
    "https://packages.termux.dev/apt/termux-main https://packages-cf.termux.dev/apt/termux-main").split()
ARCH = "aarch64"
SEEDS = ["clang", "lld"]
# packages that are never needed to RUN clang / lld (only their closure of shared libs matters)
SKIP = re.compile(r"^(python.*|perl.*|ndk-sysroot|ndk-multilib.*|libcompiler-rt.*|termux-.*|dpkg|apt|bash|"
                  r"coreutils|busybox|ca-certificates|openssl.*|libcurl|git|binutils.*|llvm|libllvm-static)$")
# libraries every Android phone provides to native programs (never bundled)
SYSTEM_LIBS = set("""libc.so libm.so libdl.so liblog.so libz.so libstdc++.so libandroid.so libEGL.so libGLESv1_CM.so
libGLESv2.so libGLESv3.so libOpenSLES.so libvulkan.so libjnigraphics.so libmediandk.so libnativewindow.so
libaaudio.so libcamera2ndk.so libsync.so libamidi.so""".split())
SYSTEM_LIBS |= set(os.environ.get("CXX_EXTRA_SYSTEM_LIBS", "").split())      # only used by the offline self test
OTHER_ARCH = {"arm-linux-androideabi", "i686-linux-android", "x86_64-linux-android", "riscv64-linux-android"}
TERMUX_PREFIX = "/data/data/com.termux/files"
MIN_API = 24

STDCPP_HEADERS = """cassert cctype cerrno cfloat ciso646 climits clocale cmath csetjmp csignal cstdarg cstddef cstdint cstdio
cstdlib cstring ctime cwchar cwctype algorithm bitset complex deque exception fstream functional iomanip ios iosfwd iostream
istream iterator limits list locale map memory new numeric ostream queue set sstream stack stdexcept streambuf string typeinfo
utility valarray vector array atomic chrono codecvt condition_variable forward_list future initializer_list mutex random ratio
regex scoped_allocator system_error thread tuple typeindex type_traits unordered_map unordered_set shared_mutex any charconv
filesystem optional memory_resource string_view variant bit compare concepts coroutine numbers ranges span version
source_location barrier latch semaphore stop_token""".split()

PVRT_C = r'''/* Pyvora runtime shim, linked into every program: makes stdout / stdin line buffered like a terminal,
   so printf("Enter: "); scanf(...) shows the prompt BEFORE the program waits for the user. */
#include <stdio.h>
__attribute__((constructor(101))) static void pv_init(void) {
    setvbuf(stdout, NULL, _IOLBF, 0);
    setvbuf(stdin, NULL, _IOLBF, 0);
}
'''

PROXY_CPP = r'''#include <bits/stdc++.h>
#include <thread>
#include <mutex>
struct Shape { virtual ~Shape() = default; virtual double area() const = 0; };
struct Sq : Shape { double s; explicit Sq(double s) : s(s) {} double area() const override { return s * s; } };
int main(int argc, char** argv) {
    std::vector<std::unique_ptr<Shape>> v;
    v.push_back(std::make_unique<Sq>(3));
    std::map<std::string, int> m{{"a", 1}, {"b", 2}};
    std::mutex mu; int total = 0;
    std::thread t([&] { std::lock_guard<std::mutex> g(mu); total += 40; });
    t.join();
    try { if (argc > 5) throw std::runtime_error("boom"); } catch (const std::exception& e) { std::cerr << e.what(); }
    std::string line;
    if (std::getline(std::cin, line)) std::cout << "got " << line << "\n";
    std::cout << "area " << v[0]->area() << " " << m["b"] << " " << total << std::endl;
    printf("done %d\n", (int)std::filesystem::path("/a/b").has_parent_path());
    return 0;
}
'''
PROXY_C = r'''#include <stdio.h>
#include <math.h>
int main(void) { printf("hello %f\n", sqrt(2.0)); return 0; }
'''


def log(*a):
    print(*a, flush=True)


def die(msg):
    log("\nFATAL: " + msg)
    sys.exit(1)


def run(cmd, **kw):
    log("$ " + " ".join(str(c) for c in cmd))
    return subprocess.run([str(c) for c in cmd], **kw)


def http_get(url, tries=5):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "pyvora-ci"})
            with urllib.request.urlopen(req, timeout=120) as r:
                return r.read()
        except Exception as e:          # noqa
            last = e
            time.sleep(2 + 3 * i)
    raise RuntimeError("download failed: %s (%s)" % (url, last))


# ----------------------------------------------------------------------------------- Termux repository
def parse_packages(text):
    out = {}
    for block in text.split("\n\n"):
        cur, key = {}, None
        for line in block.split("\n"):
            if not line.strip():
                continue
            if line[0] in " \t" and key:
                cur[key] += "\n" + line.strip()
            elif ":" in line:
                key, val = line.split(":", 1)
                cur[key.strip()] = val.strip()
        if "Package" in cur and "Filename" in cur:
            out[cur["Package"]] = cur
    return out


def load_index():
    errs = []
    for repo in REPOS:
        base = repo.rstrip("/")
        for name in ("Packages.xz", "Packages.gz", "Packages"):
            url = "%s/dists/stable/main/binary-%s/%s" % (base, ARCH, name)
            try:
                raw = http_get(url, tries=3)
                if name.endswith(".xz"):
                    raw = lzma.decompress(raw)
                elif name.endswith(".gz"):
                    raw = gzip.decompress(raw)
                idx = parse_packages(raw.decode("utf-8", "replace"))
                if "clang" in idx:
                    log("package index: %s (%d packages)" % (url, len(idx)))
                    return base, idx
                errs.append("%s: no 'clang' package" % url)
            except Exception as e:      # noqa
                errs.append("%s: %s" % (url, e))
    die("could not load a Termux package index:\n  " + "\n  ".join(errs))


def dep_names(stanza):
    res = []
    for group in re.split(r",", stanza.get("Depends", "") + "," + stanza.get("Pre-Depends", "")):
        alts = [re.sub(r"\(.*?\)|:\w+", "", a).strip() for a in group.split("|")]
        alts = [a for a in alts if a]
        if alts:
            res.append(alts)
    return res


def closure(idx, seeds):
    todo, seen = list(seeds), []
    while todo:
        n = todo.pop(0)
        if n in seen:
            continue
        if n not in idx:
            die("package '%s' is not in the Termux index" % n)
        seen.append(n)
        for alts in dep_names(idx[n]):
            pick = next((a for a in alts if a in idx and not SKIP.match(a)), None)
            if pick and pick not in seen:
                todo.append(pick)
    return seen


def download_all(base, idx, names, dest):
    os.makedirs(dest, exist_ok=True)
    files = []
    for n in names:
        st = idx[n]
        url = base + "/" + st["Filename"]
        path = os.path.join(dest, os.path.basename(st["Filename"]))
        log("  %-22s %s  (%s MB)" % (n, st.get("Version", "?"), round(int(st.get("Size", "0")) / 1e6, 1)))
        data = http_get(url)
        want = st.get("SHA256", "")
        if want and hashlib.sha256(data).hexdigest() != want:
            die("sha256 mismatch for " + n)
        with open(path, "wb") as f:
            f.write(data)
        files.append(path)
    return files


def extract_all(debs, tree):
    os.makedirs(tree, exist_ok=True)
    for d in debs:
        r = run(["dpkg-deb", "-x", d, tree])
        if r.returncode != 0:
            die("dpkg-deb failed for " + d)


# ----------------------------------------------------------------------------------- ELF helpers
def resolve_in_tree(tree, path):
    """follows symlinks, treating the Termux prefix as the tree"""
    for _ in range(12):
        if not os.path.islink(path):
            return path
        t = os.readlink(path)
        if t.startswith(TERMUX_PREFIX):
            path = os.path.join(tree, t.lstrip("/"))
        elif os.path.isabs(t):
            path = os.path.join(tree, t.lstrip("/"))
        else:
            path = os.path.normpath(os.path.join(os.path.dirname(path), t))
    return path


def is_elf_aarch64(path):
    try:
        with open(path, "rb") as f:
            h = f.read(20)
        return h[:4] == b"\x7fELF" and h[18] == 0xB7 and h[19] == 0x00
    except OSError:
        return False


def needed(readelf, path):
    r = subprocess.run([readelf, "-d", path], capture_output=True, text=True)
    return re.findall(r"Shared library: \[([^\]]+)\]", r.stdout)


def find_exe(tree, usr, pattern):
    bindir = os.path.join(usr, "bin")
    cands = sorted(n for n in os.listdir(bindir) if re.match(pattern, n))
    for n in sorted(cands, key=lambda x: (not re.search(r"\d", x), x)):
        real = resolve_in_tree(tree, os.path.join(bindir, n))
        if os.path.isfile(real) and is_elf_aarch64(real):
            return real
    return None


def build_host(readelf, tree, usr, out_dir, host_dir):
    clang = find_exe(tree, usr, r"^clang(-\d+)?$")
    lld = find_exe(tree, usr, r"^(ld\.lld|lld(-\d+)?)$")
    if not clang:
        die("no aarch64 clang executable found in " + usr + "/bin: " + str(os.listdir(os.path.join(usr, "bin"))[:80]))
    if not lld:
        die("no aarch64 lld executable found in " + usr + "/bin")
    log("clang = %s (%.1f MB)\nlld   = %s (%.1f MB)" % (clang, os.path.getsize(clang) / 1e6, lld, os.path.getsize(lld) / 1e6))

    libs = {}
    for root, _, files in os.walk(os.path.join(usr, "lib")):
        for f in files:
            if f.endswith(".so") or ".so." in f:
                libs.setdefault(f, os.path.join(root, f))

    bundle, missing, queue = {}, set(), [clang, lld]
    while queue:
        cur = queue.pop()
        for n in needed(readelf, cur):
            if n in SYSTEM_LIBS or n in bundle:
                continue
            p = libs.get(n)
            if not p:
                missing.add(n)
                continue
            real = resolve_in_tree(tree, p)
            if not os.path.isfile(real) or not is_elf_aarch64(real):
                missing.add(n)
                continue
            bundle[n] = real
            queue.append(real)
    if missing:
        die("shared libraries needed but not found in the packages: " + ", ".join(sorted(missing)))

    # the app starts them through the system linker (/system/bin/linker64 bin/clang ...); lld decides what it is from its
    # file name, so the file is called ld.lld
    os.makedirs(os.path.join(host_dir, "bin"), exist_ok=True)
    shutil.copyfile(clang, os.path.join(host_dir, "bin", "clang"))
    shutil.copyfile(lld, os.path.join(host_dir, "bin", "ld.lld"))
    os.makedirs(os.path.join(host_dir, "lib"), exist_ok=True)
    for n, p in sorted(bundle.items()):
        shutil.copyfile(p, os.path.join(host_dir, "lib", n))
    log("bundled shared libraries (%d):" % len(bundle))
    for n, p in sorted(bundle.items()):
        log("   %-28s %7.1f MB" % (n, os.path.getsize(p) / 1e6))
    return bundle


def zip_multi(dest, parts):
    """parts = [(root, [entries]), ...] ; entries are files or folders below root (their relative paths are kept)"""
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for src_root, entries in parts:
            for e in entries:
                base = os.path.join(src_root, e)
                if os.path.isfile(base):
                    z.write(base, e)
                    continue
                for root, _, files in os.walk(base):
                    for f in sorted(files):
                        full = os.path.join(root, f)
                        z.write(full, os.path.relpath(full, src_root))


def dir_size(path):
    return sum(os.path.getsize(os.path.join(r, f)) for r, _, fs in os.walk(path) for f in fs)


def ndk_revision(ndk):
    try:
        for line in open(os.path.join(ndk, "source.properties")):
            if line.startswith("Pkg.Revision"):
                return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return "unknown"


# ----------------------------------------------------------------------------------- target (NDK) side
def ndk_llvm(ndk):
    p = os.path.join(ndk, "toolchains", "llvm", "prebuilt", "linux-x86_64")
    if not os.path.isdir(p):
        die("NDK llvm folder not found: " + p)
    return p


def build_target(ndk, usr, tdir):
    llvm = ndk_llvm(ndk)
    sr = os.path.join(llvm, "sysroot")
    tsr = os.path.join(tdir, "sysroot")

    # headers (bionic + libc++), only the arm64 asm headers are kept
    shutil.copytree(os.path.join(sr, "usr", "include"), os.path.join(tsr, "usr", "include"),
                    ignore=lambda d, names: [n for n in names if n in OTHER_ARCH])
    # libs: everything unversioned + the API folders we support
    ldir = os.path.join(sr, "usr", "lib", "aarch64-linux-android")
    tl = os.path.join(tsr, "usr", "lib", "aarch64-linux-android")
    os.makedirs(tl, exist_ok=True)
    apis = []
    for n in sorted(os.listdir(ldir)):
        p = os.path.join(ldir, n)
        if os.path.isdir(p):
            if n.isdigit() and int(n) >= MIN_API:
                shutil.copytree(p, os.path.join(tl, n))
                apis.append(int(n))
        else:
            shutil.copyfile(p, os.path.join(tl, n))
    apis.sort()
    if not apis:
        die("no API folders >= %d in %s" % (MIN_API, ldir))
    for need in ("libc++_static.a", "libc++abi.a"):
        if not os.path.isfile(os.path.join(tl, need)):
            die("NDK sysroot has no " + need + " (found: " + ", ".join(sorted(os.listdir(tl))[:40]) + ")")
    for need in ("crtbegin_dynamic.o", "crtend_android.o", "libc.so", "libm.so", "libdl.so"):
        if not os.path.isfile(os.path.join(tl, str(apis[0]), need)):
            die("NDK sysroot API %d has no %s" % (apis[0], need))

    # libc++ headers + the target specific __config_site
    inc = os.path.join(tsr, "usr", "include")
    if not os.path.isfile(os.path.join(inc, "c++", "v1", "vector")):
        die("libc++ headers are not in " + inc + "/c++/v1")
    cfg = None
    for root, _, files in os.walk(inc):
        if "__config_site" in files:
            cfg = root
            break
    if not cfg:
        die("__config_site not found in the NDK headers")
    includes = []
    if os.path.relpath(cfg, tdir) != os.path.join("sysroot", "usr", "include", "c++", "v1"):
        includes.append(os.path.relpath(cfg, tdir))
    includes.append(os.path.join("sysroot", "usr", "include", "c++", "v1"))

    # clang resource dir: builtin headers of THE SAME clang that runs on the phone (Termux) + NDK compiler-rt
    res = os.path.join(tdir, "res")
    clang_inc = None
    cdir = os.path.join(usr, "lib", "clang")
    if os.path.isdir(cdir):
        for v in sorted(os.listdir(cdir)):
            if os.path.isfile(os.path.join(cdir, v, "include", "stddef.h")):
                clang_inc = os.path.join(cdir, v, "include")
    if not clang_inc:
        die("the Termux clang package has no lib/clang/*/include/stddef.h")
    shutil.copytree(clang_inc, os.path.join(res, "include"))
    ndk_clang = sorted(d for d in os.listdir(os.path.join(llvm, "lib", "clang")))
    ndk_lin = os.path.join(llvm, "lib", "clang", ndk_clang[-1], "lib", "linux")
    os.makedirs(os.path.join(res, "lib", "linux"), exist_ok=True)
    b = os.path.join(ndk_lin, "libclang_rt.builtins-aarch64-android.a")
    if not os.path.isfile(b):
        die("NDK has no " + b)
    shutil.copyfile(b, os.path.join(res, "lib", "linux", "libclang_rt.builtins-aarch64-android.a"))
    if os.path.isdir(os.path.join(ndk_lin, "aarch64")):
        shutil.copytree(os.path.join(ndk_lin, "aarch64"), os.path.join(res, "lib", "linux", "aarch64"))
    else:
        log("note: NDK has no lib/linux/aarch64 (libunwind) folder")

    # bits/stdc++.h (libc++ has none, many programs use it)
    sb = os.path.join(tdir, "inc", "bits")
    os.makedirs(sb, exist_ok=True)
    with open(os.path.join(sb, "stdc++.h"), "w") as f:
        f.write("/* Pyvora: replacement for libstdc++'s <bits/stdc++.h> */\n#pragma once\n")
        for h in STDCPP_HEADERS:
            f.write("#if __has_include(<%s>)\n#include <%s>\n#endif\n" % (h, h))

    # runtime shim
    os.makedirs(os.path.join(tdir, "rt"), exist_ok=True)
    src = os.path.join(os.path.dirname(tdir), "pvrt.c")
    with open(src, "w") as f:
        f.write(PVRT_C)
    r = run([os.path.join(llvm, "bin", "clang"), "--target=aarch64-linux-android%d" % apis[0], "--sysroot=" + tsr,
             "-O2", "-fPIC", "-c", src, "-o", os.path.join(tdir, "rt", "pvrt.o")])
    if r.returncode != 0:
        die("could not compile pvrt.c")
    return apis, includes, ndk_lin


def proxy_test(ndk, tdir, apis, includes, work):
    """Compiles + links a real C++ and a real C program for Android with the NDK clang, using OUR sysroot / flags."""
    llvm = ndk_llvm(ndk)
    bin_ = os.path.join(llvm, "bin")
    px = os.path.join(work, "proxy")
    shutil.rmtree(px, ignore_errors=True)
    os.makedirs(px)
    # resource dir for the NDK clang: ITS OWN builtin headers + OUR (packaged) lib folder
    pres = os.path.join(px, "res")
    nclang = sorted(os.listdir(os.path.join(llvm, "lib", "clang")))[-1]
    shutil.copytree(os.path.join(llvm, "lib", "clang", nclang, "include"), os.path.join(pres, "include"))
    shutil.copytree(os.path.join(tdir, "res", "lib"), os.path.join(pres, "lib"))
    with open(os.path.join(px, "t.cpp"), "w") as f:
        f.write(PROXY_CPP)
    with open(os.path.join(px, "t.c"), "w") as f:
        f.write(PROXY_C)
    api = apis[-1]
    ld = os.path.join(bin_, "ld.lld")
    front = ["--no-default-config", "--target=aarch64-linux-android%d" % api, "--sysroot=" + os.path.join(tdir, "sysroot"),
             "-resource-dir=" + pres, "-fno-color-diagnostics"]
    cflags = ["-std=gnu++20", "-nostdinc++"]
    for i in includes:
        cflags += ["-isystem", os.path.join(tdir, i)]
    cflags += ["-isystem", os.path.join(tdir, "inc"), "-O2", "-Wall", "-fPIE"]
    rt = os.path.join(tdir, "rt", "pvrt.o")

    # C++: compile (-c), then ask for the link command exactly like the app does (-###), then link by hand
    r = run([os.path.join(bin_, "clang++")] + front + cflags + ["-c", "t.cpp", "-o", "t.o"], cwd=px)
    if r.returncode != 0:
        die("PROXY: C++ compile failed")
    link = [os.path.join(bin_, "clang++")] + front + ["-fuse-ld=lld", "--ld-path=" + ld, "t.o", rt,
                                                      "-nostdlib++", "-lc++_static", "-lc++abi", "-o", "hello_cpp"]
    r = run(link + ["-###"], cwd=px, capture_output=True, text=True)
    cmds = [l for l in (r.stderr or "").splitlines() if l.strip().startswith('"')]
    log((r.stderr or "")[-1500:])
    if not cmds:
        die("PROXY: '-###' printed no commands (the app parses them)")
    toks = re.findall(r'"((?:[^"\\]|\\.)*)"', cmds[-1])
    toks = [re.sub(r"\\(.)", r"\1", t) for t in toks]
    if os.path.basename(toks[0]) != "ld.lld":
        die("PROXY: the first token of the link command is not ld.lld: " + toks[0])
    r = run(toks, cwd=px)
    if r.returncode != 0:
        die("PROXY: link of the C++ program failed")

    # C
    r = run([os.path.join(bin_, "clang")] + front + ["-std=gnu17", "-O2", "-fPIE", "-c", "t.c", "-o", "c.o"], cwd=px)
    if r.returncode != 0:
        die("PROXY: C compile failed")
    r = run([os.path.join(bin_, "clang")] + front + ["-fuse-ld=lld", "--ld-path=" + ld, "c.o", rt, "-o", "hello_c"], cwd=px)
    if r.returncode != 0:
        die("PROXY: link of the C program failed")

    rd = os.path.join(bin_, "llvm-readelf")
    for exe in ("hello_cpp", "hello_c"):
        d = subprocess.run([rd, "-d", os.path.join(px, exe)], capture_output=True, text=True).stdout
        h = subprocess.run([rd, "-lW", os.path.join(px, exe)], capture_output=True, text=True).stdout
        nd = sorted(re.findall(r"Shared library: \[([^\]]+)\]", d))
        log("%s NEEDED = %s" % (exe, nd))
        if "/system/bin/linker64" not in h:
            die("PROXY: %s does not use /system/bin/linker64" % exe)
        bad = [n for n in nd if n not in ("libc.so", "libm.so", "libdl.so")]
        if bad:
            die("PROXY: %s needs libraries the phone may not have: %s" % (exe, bad))
    log("PROXY TEST OK: real C and C++ programs were compiled and linked for Android with the packaged files")


# ----------------------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--work", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--ndk", default=os.environ.get("ANDROID_NDK_HOME", ""))
    ap.add_argument("--readelf", default=None, help="readelf to use (default: the NDK llvm-readelf)")
    ap.add_argument("--skip-proxy", action="store_true")
    a = ap.parse_args()
    if not a.ndk or not os.path.isdir(a.ndk):
        die("--ndk / ANDROID_NDK_HOME is not set or does not exist")
    readelf = a.readelf or os.path.join(ndk_llvm(a.ndk), "bin", "llvm-readelf")

    shutil.rmtree(a.work, ignore_errors=True)
    shutil.rmtree(a.out, ignore_errors=True)
    os.makedirs(a.work)
    os.makedirs(a.out)

    base, idx = load_index()
    names = closure(idx, SEEDS)
    log("packages to download (%d): %s" % (len(names), ", ".join(names)))
    debs = download_all(base, idx, names, os.path.join(a.work, "debs"))
    tree = os.path.join(a.work, "tree")
    extract_all(debs, tree)
    usr = os.path.join(tree, TERMUX_PREFIX.lstrip("/"), "usr")
    if not os.path.isdir(usr):
        die("unexpected package layout, no " + usr)

    host = os.path.join(a.work, "host")
    bundle = build_host(readelf, tree, usr, a.out, host)
    tdir = os.path.join(a.work, "target")
    apis, includes, _ = build_target(a.ndk, usr, tdir)
    if not a.skip_proxy:
        proxy_test(a.ndk, tdir, apis, includes, a.work)

    clang_ver = idx["clang"].get("Version", "?")
    ident = hashlib.sha256(json.dumps([clang_ver, ndk_revision(a.ndk), sorted((n, os.path.getsize(p)) for n, p in bundle.items())]).encode()).hexdigest()[:12]
    manifest = {
        "id": ident, "format": 1, "pack": "cpp", "clang_package": clang_ver,
        "clang": "bin/clang", "lld": "bin/ld.lld", "exec": ["bin/clang", "bin/ld.lld"],
        "sysroot": "sysroot", "res": "res", "extra_include": "inc",
        "includes": includes, "rt": os.path.join("rt", "pvrt.o"),
        "link_libs": ["-lc++_static", "-lc++abi"], "apis": apis,
    }
    stage = os.path.join(a.work, "stage")
    os.makedirs(stage, exist_ok=True)
    with open(os.path.join(stage, "manifest.json"), "w") as f:
        json.dump(manifest, f, indent=1)
    zpath = os.path.join(a.out, "cpp-arm64.zip")
    zip_multi(zpath, [(host, ["bin", "lib"]), (tdir, ["sysroot", "res", "inc", "rt"]), (stage, ["manifest.json"])])
    unpacked = dir_size(host) + dir_size(tdir)
    h = hashlib.sha256()
    with open(zpath, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    entry = {
        "id": "cpp", "name": "C / C++",
        "desc": "Real clang compiler on your phone (C17, C++20), with libc++ and <bits/stdc++.h>.",
        "version": "%s-%s" % (clang_ver, ident), "format": 1, "abi": "arm64-v8a",
        "file": "cpp-arm64.zip", "size": os.path.getsize(zpath), "sha256": h.hexdigest(),
        "install_mb": int(unpacked / 1048576) + 5,
    }
    with open(os.path.join(a.out, "cpp-entry.json"), "w") as f:
        json.dump(entry, f, indent=1)
    open(os.path.join(a.out, "pack_id.txt"), "w").write(ident)
    open(os.path.join(a.out, ".complete"), "w").write(ident)
    log("\n=== pack ready ===\n" + json.dumps(entry, indent=1))
    log("  %-28s %7.1f MB (unpacked about %d MB)" % ("cpp-arm64.zip", os.path.getsize(zpath) / 1e6, entry["install_mb"]))


if __name__ == "__main__":
    main()
