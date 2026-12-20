#!/usr/bin/env python3
"""
Builds the KOTLIN LANGUAGE PACK for Pyvora (arm64): ONE zip the app downloads when the user asks for Kotlin.

  runtime  : a real OpenJDK (JVM) built for Android/aarch64, taken from the Termux package repository
  compiler : the official Kotlin compiler (kotlinc, pure Java) from the JetBrains GitHub release
  launcher : bin/pvjava  - a tiny program (pvjava.c, built here with the NDK) that starts the JVM. The app has to start every
             program through /system/bin/linker64 (Android 10+), and then the normal `java` cannot find its own folder.
  runner   : kotlin/pvrun.jar - finds `fun main()` in the compiled classes and runs it (PvRun.java)

Output (in --out):
  kotlin-arm64.zip   bin/pvjava  lib/*.so  jre/  kotlin/lib/*.jar  kotlin/pvrun.jar  manifest.json
  kotlin-entry.json  the registry entry (id, version, size, sha256, ...) - registry.py puts it into packs.json
  pack_id.txt        short id of this build
  .complete

What can be checked on the CI machine IS checked: the SAME kotlinc jars + the SAME command lines the app uses are run with the
CI machine's own JDK (compile + run of real Kotlin programs, with stdin, Arabic text, coroutines, compile errors).
"""
import argparse, hashlib, json, os, re, shutil, subprocess, sys, urllib.request, zipfile

import build_cxx_toolchain as cx          # same folder: Termux index / download / ELF helpers are shared

log, die, run = cx.log, cx.die, cx.run

JDK_CANDIDATES = os.environ.get("KT_JDK", "openjdk-21 openjdk-17").split()
KOTLIN_VERSION = os.environ.get("KT_VERSION", "").strip()      # empty = newest stable release
KOTLIN_FALLBACK = "2.2.0"
LINKER = "/system/bin/linker64"
API = 24

# packages that are never needed to RUN the JVM (desktop / graphics / audio stuff only the AWT libraries use)
cx.SKIP = re.compile(
    r"^(python.*|perl.*|ndk-sysroot|ndk-multilib.*|libcompiler-rt.*|termux-.*|dpkg|apt|bash|coreutils|busybox|ca-certificates|"
    r"ca-certificates-java|openssl.*|libcurl|git|binutils.*|llvm|libllvm-static|"
    r"libx11|libxext|libxi|libxrender|libxtst|libxrandr|libxcb|libxau|libxdmcp|libxfixes|libxcursor|libxinerama|libxcomposite|"
    r"libxdamage|libxxf86vm|libxkbfile|xorg-.*|libcups|cups|alsa-lib|fontconfig|freetype|harfbuzz|libpng|libjpeg-turbo|littlecms|"
    r"giflib|gtk.*|glib|libcairo|pango|at-spi2.*|dbus|libwayland.*|libxkbcommon|openjdk-\d+-x)$")

# libraries that only the desktop parts of the JDK (AWT, sound, debugger ...) use: not copied
EXCL_SO = re.compile(r"^lib(awt.*|jawt|splashscreen|fontmanager|lcms|javajpeg|mlib_image|freetype|jsound|j2pkcs11|j2pcsc|j2gss|"
                     r"saproc|jdwp|dt_socket|attach|instrument|jaas|prefs|rmi|management_agent|harfbuzz|sctp|jli|jsig.*)\.so")
EXCL_DIRS = {"bin", "include", "jmods", "man", "demo", "sample", "legal", "docs"}
EXCL_FILES = {"src.zip", "ct.sym"}

# kotlin/lib/*.jar that are kept (the rest of the distribution - scripting, plugins, maven ... - is not needed to compile .kt files)
KEEP_JAR = re.compile(r"^(kotlin-compiler|kotlin-stdlib|kotlin-stdlib-jdk7|kotlin-stdlib-jdk8|kotlin-reflect|kotlin-script-runtime|"
                      r"kotlin-annotations-jvm|annotations-13\.0|trove4j|kotlinx-coroutines-core-jvm|kotlin-daemon)\.jar$")
COMPILER_CP_ORDER = ["kotlin-compiler.jar", "kotlin-stdlib.jar", "kotlin-reflect.jar", "kotlin-script-runtime.jar",
                     "kotlin-daemon.jar", "trove4j.jar", "annotations-13.0.jar", "kotlin-annotations-jvm.jar",
                     "kotlinx-coroutines-core-jvm.jar", "kotlin-stdlib-jdk7.jar", "kotlin-stdlib-jdk8.jar"]
USER_CP_ORDER = ["kotlin-stdlib.jar", "kotlin-stdlib-jdk7.jar", "kotlin-stdlib-jdk8.jar", "kotlin-reflect.jar",
                 "kotlinx-coroutines-core-jvm.jar"]

COMMON_JVM = ["-Dfile.encoding=UTF-8", "-Dsun.jnu.encoding=UTF-8", "-Dstdout.encoding=UTF-8", "-Dstderr.encoding=UTF-8",
              "-Dstdin.encoding=UTF-8", "-Djava.awt.headless=true", "-XX:+UseSerialGC", "-XX:-UsePerfData", "-XX:-PrintWarnings"]
COMPILE_JVM = ["-Xmx1024m", "-Xms64m", "-XX:TieredStopAtLevel=1", "-Dkotlin.colors.enabled=false", "-Djansi.passthrough=true"]
RUN_JVM = ["-Xmx512m"]
COMPILE_ARGS = ["-no-stdlib", "-no-reflect"]
COMPILER_MAIN = "org.jetbrains.kotlin.cli.jvm.K2JVMCompiler"

# ----------------------------------------------------------------------------------- the command lines
# The Android app (KotlinToolchain.kt) builds exactly the same command lines from manifest.json.  The self test below runs
# them with the CI machine's JDK, so what is tested here is what the phone will run.
def build_compile_cmd(man, root, jre, outdir, sources, java=None, kotlin_home=None):
    comp_cp = ":".join(os.path.join(root, p) for p in man["compiler_cp"])
    user_cp = ":".join(os.path.join(root, p) for p in man["user_cp"])
    jvm = man["common_jvm"] + man["compile_jvm"] + ["-Dkotlin.home=" + (kotlin_home or os.path.join(root, "kotlin"))]
    tail = man["compile_args"] + ["-jdk-home", jre, "-classpath", user_cp, "-d", outdir] + list(sources)
    if java:        # CI: the host JDK starts it
        return [java] + jvm + ["-cp", comp_cp, man["compiler_main"]] + tail
    return [LINKER, os.path.join(root, man["launcher"]), jre] + ["-J" + j for j in jvm] + ["-cp", comp_cp, man["compiler_main"]] + tail


def build_run_cmd(man, root, jre, outdir, hint, java=None):
    cp = ":".join([outdir] + [os.path.join(root, p) for p in man["user_cp"]] + [os.path.join(root, man["runner_jar"])])
    jvm = man["common_jvm"] + man["run_jvm"]
    if java:
        return [java] + jvm + ["-cp", cp, man["runner_main"], outdir, hint]
    return [LINKER, os.path.join(root, man["launcher"]), jre] + ["-J" + j for j in jvm] + ["-cp", cp, man["runner_main"], outdir, hint]


# ----------------------------------------------------------------------------------- Kotlin compiler
def github_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "pyvora-ci", "Accept": "application/vnd.github+json"})
    tok = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if tok:
        req.add_header("Authorization", "Bearer " + tok)
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode("utf-8"))


def kotlin_zip():
    ver = KOTLIN_VERSION
    if not ver:
        try:
            rel = github_json("https://api.github.com/repos/JetBrains/kotlin/releases/latest")
            ver = rel["tag_name"].lstrip("v")
            log("newest Kotlin release: " + ver)
        except Exception as e:          # noqa
            ver = KOTLIN_FALLBACK
            log("could not ask GitHub for the newest Kotlin (%s): using %s" % (e, ver))
    url = "https://github.com/JetBrains/kotlin/releases/download/v%s/kotlin-compiler-%s.zip" % (ver, ver)
    log("downloading " + url)
    data = cx.http_get(url)
    return ver, data


def install_kotlin(stage):
    ver, data = kotlin_zip()
    zpath = os.path.join(os.path.dirname(stage), "kotlin-compiler.zip")
    with open(zpath, "wb") as f:
        f.write(data)
    dest = os.path.join(stage, "kotlin", "lib")
    os.makedirs(dest, exist_ok=True)
    kept = []
    with zipfile.ZipFile(zpath) as z:
        for n in z.namelist():
            m = re.match(r"^kotlinc/lib/([^/]+\.jar)$", n)
            if m and KEEP_JAR.match(m.group(1)):
                with z.open(n) as src, open(os.path.join(dest, m.group(1)), "wb") as out:
                    shutil.copyfileobj(src, out)
                kept.append(m.group(1))
    for need in ("kotlin-compiler.jar", "kotlin-stdlib.jar"):
        if need not in kept:
            die("the Kotlin %s zip has no kotlinc/lib/%s (jars found: %s)" % (ver, need, ", ".join(sorted(kept))))
    for n in kept:
        log("   %-36s %6.1f MB" % (n, os.path.getsize(os.path.join(dest, n)) / 1e6))
    comp = [os.path.join("kotlin", "lib", n) for n in COMPILER_CP_ORDER if n in kept]
    user = [os.path.join("kotlin", "lib", n) for n in USER_CP_ORDER if n in kept]
    return ver, comp, user


# ----------------------------------------------------------------------------------- JDK (runtime) from Termux
def find_jdk_home(tree):
    for root, dirs, files in os.walk(tree):
        if "libjvm.so" in files and os.path.basename(root) == "server" and os.path.basename(os.path.dirname(root)) == "lib":
            return os.path.dirname(os.path.dirname(root))
    return None


def copy_jre(tree, home, dest, host_arch_ok=False):
    """copies the runtime image (lib/modules, conf, ...) without the desktop parts; symlinks are turned into real files"""
    n_files = 0
    for root, dirs, files in os.walk(home):
        rel = os.path.relpath(root, home)
        if rel == ".":
            dirs[:] = [d for d in dirs if d not in EXCL_DIRS]
        for d in list(dirs):
            if os.path.islink(os.path.join(root, d)):
                dirs.remove(d)
        os.makedirs(os.path.join(dest, rel), exist_ok=True)
        for f in files:
            if f in EXCL_FILES or EXCL_SO.match(f):
                continue
            src = os.path.join(root, f)
            real = cx.resolve_in_tree(tree, src) if os.path.islink(src) else src
            if not os.path.isfile(real):
                continue
            shutil.copyfile(real, os.path.join(dest, rel, f))
            n_files += 1
    log("runtime image: %d files, %.1f MB" % (n_files, cx.dir_size(dest) / 1e6))
    for need in ("lib/server/libjvm.so", "lib/libjava.so", "lib/modules"):
        if not os.path.isfile(os.path.join(dest, need)):
            die("the JDK package has no " + need + " (found in lib: " + ", ".join(sorted(os.listdir(os.path.join(dest, "lib")))[:40]) + ")")


def bundle_libs(readelf, tree, usr, jre, libdir, host_arch_ok=False):
    """every shared library the JVM's own libraries need and the phone does not have (libc++, libiconv, libandroid-shmem ...)"""
    pool = {}
    for root, _, files in os.walk(os.path.join(usr, "lib")):
        for f in files:
            if f.endswith(".so") or ".so." in f:
                pool.setdefault(f, os.path.join(root, f))
    provided = set()
    start = []
    for sub in ("lib", os.path.join("lib", "server")):
        d = os.path.join(jre, sub)
        for f in os.listdir(d):
            if f.endswith(".so"):
                provided.add(f)
                start.append(os.path.join(d, f))
    bundle, missing, queue = {}, set(), list(start)
    while queue:
        cur = queue.pop()
        for n in cx.needed(readelf, cur):
            if n in cx.SYSTEM_LIBS or n in bundle or n in provided:
                continue
            p = pool.get(n)
            if not p:
                missing.add(n)
                continue
            real = cx.resolve_in_tree(tree, p)
            if not os.path.isfile(real) or not (host_arch_ok or cx.is_elf_aarch64(real)):
                missing.add(n)
                continue
            bundle[n] = real
            queue.append(real)
    if missing:
        die("shared libraries needed by the JVM but not found in the packages: " + ", ".join(sorted(missing)))
    os.makedirs(libdir, exist_ok=True)
    for n, p in sorted(bundle.items()):
        shutil.copyfile(p, os.path.join(libdir, n))
    log("bundled shared libraries (%d):" % len(bundle))
    for n, p in sorted(bundle.items()):
        log("   %-28s %7.1f MB" % (n, os.path.getsize(p) / 1e6))
    return bundle


# ----------------------------------------------------------------------------------- pvjava (launcher) + pvrun.jar (runner)
def host_jdk():
    jh = os.environ.get("JAVA_HOME", "")
    if not (jh and os.path.isfile(os.path.join(jh, "bin", "java"))):
        j = shutil.which("java")
        jh = os.path.dirname(os.path.dirname(os.path.realpath(j))) if j else ""
    if not jh or not os.path.isfile(os.path.join(jh, "bin", "java")):
        die("no JDK on this machine (JAVA_HOME / java): add actions/setup-java to the workflow")
    return jh


def build_pvjava(ndk, here, outdir):
    jh = host_jdk()
    inc = os.path.join(jh, "include")
    if not os.path.isfile(os.path.join(inc, "jni.h")):
        die("no jni.h in %s: the host needs a full JDK (not a JRE)" % inc)
    llvm = cx.ndk_llvm(ndk)
    cc = os.path.join(llvm, "bin", "aarch64-linux-android%d-clang" % API)
    if not os.path.isfile(cc):
        die("NDK compiler not found: " + cc)
    os.makedirs(outdir, exist_ok=True)
    out = os.path.join(outdir, "pvjava")
    r = run([cc, "-O2", "-fPIE", "-pie", "-I" + inc, "-I" + os.path.join(inc, "linux"), os.path.join(here, "pvjava.c"), "-o", out])
    if r.returncode != 0:
        die("could not compile pvjava.c")
    rd = os.path.join(llvm, "bin", "llvm-readelf")
    d = subprocess.run([rd, "-d", out], capture_output=True, text=True).stdout
    h = subprocess.run([rd, "-lW", out], capture_output=True, text=True).stdout
    nd = sorted(re.findall(r"Shared library: \[([^\]]+)\]", d))
    log("pvjava NEEDED = %s" % nd)
    if "/system/bin/linker64" not in h:
        die("pvjava does not use /system/bin/linker64")
    bad = [n for n in nd if n not in ("libc.so", "libm.so", "libdl.so")]
    if bad:
        die("pvjava needs libraries the phone may not have: %s" % bad)
    os.chmod(out, 0o755)
    return out


def build_pvrun(here, work, stage):
    jh = host_jdk()
    javac = os.path.join(jh, "bin", "javac")
    if not os.path.isfile(javac):
        die("no javac in " + jh)
    cls = os.path.join(work, "pvrun_classes")
    shutil.rmtree(cls, ignore_errors=True)
    os.makedirs(cls)
    r = run([javac, "--release", "17", "-d", cls, os.path.join(here, "PvRun.java")])
    if r.returncode != 0:
        die("could not compile PvRun.java")
    jar = os.path.join(stage, "kotlin", "pvrun.jar")
    os.makedirs(os.path.dirname(jar), exist_ok=True)
    with zipfile.ZipFile(jar, "w", zipfile.ZIP_DEFLATED) as z:
        for root, _, files in os.walk(cls):
            for f in files:
                full = os.path.join(root, f)
                z.write(full, os.path.relpath(full, cls))
    return jar


# ----------------------------------------------------------------------------------- self test (host JDK, real kotlinc, real command lines)
TEST_MAIN = r'''import kotlinx.coroutines.*

data class Point(val x: Int, val y: Int)

fun describe(n: Int) = when {
    n < 0 -> "negative"
    n == 0 -> "zero"
    else -> "positive"
}

fun main() {
    println("مرحبا Kotlin")
    print("name? ")
    val name = readLine() ?: "nobody"
    println("hello $name, ${describe(5)}, ${Point(1, 2)}")
    val sum = runBlocking {
        val a = async { delay(10); 20 }
        val b = async { delay(10); 22 }
        a.await() + b.await()
    }
    println("coroutines: $sum")
    println(listOf(3, 1, 2).sorted().joinToString())
    val util = helper(4)
    println("helper: $util")
    if (name == "exit") kotlin.system.exitProcess(7)
    if (name == "boom") error("boom!")
}
'''
TEST_UTIL = '''fun helper(n: Int): Int = n * n
'''
TEST_BAD = '''fun main() {
    val x: Int = "text"
    println(x)
}
'''


def selftest(man, root, work):
    jh = host_jdk()
    java = os.path.join(jh, "bin", "java")
    src = os.path.join(work, "selftest")
    shutil.rmtree(src, ignore_errors=True)
    os.makedirs(src)
    for n, t in (("Main.kt", TEST_MAIN), ("Util.kt", TEST_UTIL)):
        with open(os.path.join(src, n), "w", encoding="utf-8") as f:
            f.write(t)
    out = os.path.join(work, "selftest_out")
    shutil.rmtree(out, ignore_errors=True)
    os.makedirs(out)
    cmd = build_compile_cmd(man, root, jh, out, ["Main.kt", "Util.kt"], java=java)
    r = run(cmd, cwd=src, capture_output=True, text=True)
    log((r.stdout or "") + (r.stderr or ""))
    if r.returncode != 0:
        die("SELFTEST: the Kotlin compiler failed on a normal program")
    for need in ("MainKt.class", "UtilKt.class"):
        if not os.path.isfile(os.path.join(out, need)):
            die("SELFTEST: kotlinc did not write " + need)

    def go(stdin_text, want_code, want_out):
        r2 = run(build_run_cmd(man, root, jh, out, "MainKt", java=java), input=stdin_text, capture_output=True, text=True, encoding="utf-8")
        log("stdout: " + r2.stdout + "stderr: " + r2.stderr + "exit: %d" % r2.returncode)
        if r2.returncode != want_code:
            die("SELFTEST: exit code %d, wanted %d" % (r2.returncode, want_code))
        for w in want_out:
            if w not in (r2.stdout + r2.stderr):
                die("SELFTEST: output has no %r" % w)

    go("كيرلس\n", 0, ["مرحبا Kotlin", "name? ", "hello كيرلس, positive, Point(x=1, y=2)", "coroutines: 42", "1, 2, 3", "helper: 16"])
    go("exit\n", 7, ["hello exit"])
    go("boom\n", 1, ["Exception in thread \"main\"", "IllegalStateException", "boom!", "Main.kt:"])

    # a compile error: the message has the form  Bad.kt:2:18: error: ...   (the app turns it into a tappable link)
    with open(os.path.join(src, "Bad.kt"), "w") as f:
        f.write(TEST_BAD)
    out2 = os.path.join(work, "selftest_bad")
    shutil.rmtree(out2, ignore_errors=True)
    os.makedirs(out2)
    r = run(build_compile_cmd(man, root, jh, out2, ["Bad.kt"], java=java), cwd=src, capture_output=True, text=True)
    txt = (r.stdout or "") + (r.stderr or "")
    log(txt)
    if r.returncode == 0:
        die("SELFTEST: kotlinc accepted a program with a type error")
    if not re.search(r"Bad\.kt:\d+:\d+: error:", txt):
        die("SELFTEST: the error message does not look like  Bad.kt:2:18: error: ...  (the app's link detection needs that)")
    log("SELFTEST OK: real Kotlin programs were compiled and run with the packaged kotlinc jars and the app's command lines")


# ----------------------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--work", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--ndk", default=os.environ.get("ANDROID_NDK_HOME", ""))
    ap.add_argument("--readelf", default=None)
    ap.add_argument("--skip-selftest", action="store_true")
    a = ap.parse_args()
    if not a.ndk or not os.path.isdir(a.ndk):
        die("--ndk / ANDROID_NDK_HOME is not set or does not exist")
    readelf = a.readelf or os.path.join(cx.ndk_llvm(a.ndk), "bin", "llvm-readelf")
    here = os.path.dirname(os.path.abspath(__file__))

    shutil.rmtree(a.work, ignore_errors=True)
    shutil.rmtree(a.out, ignore_errors=True)
    os.makedirs(a.work)
    os.makedirs(a.out)

    base, idx = cx.load_index()
    jdk_pkg = next((p for p in JDK_CANDIDATES if p in idx), None)
    if not jdk_pkg:
        die("none of %s is in the Termux index" % JDK_CANDIDATES)
    log("JDK package: %s %s" % (jdk_pkg, idx[jdk_pkg].get("Version", "?")))
    names = cx.closure(idx, [jdk_pkg])
    log("packages to download (%d): %s" % (len(names), ", ".join(names)))
    debs = cx.download_all(base, idx, names, os.path.join(a.work, "debs"))
    tree = os.path.join(a.work, "tree")
    cx.extract_all(debs, tree)
    usr = os.path.join(tree, cx.TERMUX_PREFIX.lstrip("/"), "usr")
    home = find_jdk_home(tree)
    if not home:
        die("no lib/server/libjvm.so in the %s package" % jdk_pkg)
    log("JDK home in the package: " + os.path.relpath(home, tree))

    stage = os.path.join(a.work, "stage")
    os.makedirs(stage)
    jre = os.path.join(stage, "jre")
    copy_jre(tree, home, jre)
    bundle = bundle_libs(readelf, tree, usr, jre, os.path.join(stage, "lib"))
    kver, comp_cp, user_cp = install_kotlin(stage)
    build_pvrun(here, a.work, stage)
    os.makedirs(os.path.join(stage, "bin"), exist_ok=True)
    shutil.copyfile(build_pvjava(a.ndk, here, os.path.join(a.work, "pvjava_out")), os.path.join(stage, "bin", "pvjava"))

    jdk_ver = idx[jdk_pkg].get("Version", "?")
    src_hash = hashlib.sha256(b"".join(open(os.path.join(here, n), "rb").read() for n in ("pvjava.c", "PvRun.java"))).hexdigest()
    ident = hashlib.sha256(json.dumps([kver, jdk_ver, src_hash, sorted((n, os.path.getsize(p)) for n, p in bundle.items())]).encode()).hexdigest()[:12]
    manifest = {
        "id": ident, "format": 1, "pack": "kotlin", "kotlin_version": kver, "jdk_package": jdk_pkg + " " + jdk_ver,
        "launcher": "bin/pvjava", "exec": ["bin/pvjava"],
        "jre": "jre", "lib_dirs": ["lib", "jre/lib", "jre/lib/server"],
        "compiler_cp": comp_cp, "compiler_main": COMPILER_MAIN, "user_cp": user_cp,
        "runner_jar": "kotlin/pvrun.jar", "runner_main": "PvRun",
        "common_jvm": COMMON_JVM, "compile_jvm": COMPILE_JVM, "run_jvm": RUN_JVM, "compile_args": COMPILE_ARGS,
    }
    with open(os.path.join(stage, "manifest.json"), "w") as f:
        json.dump(manifest, f, indent=1)

    if not a.skip_selftest:
        selftest(manifest, stage, a.work)

    zpath = os.path.join(a.out, "kotlin-arm64.zip")
    cx.zip_multi(zpath, [(stage, ["bin", "lib", "jre", "kotlin", "manifest.json"])])
    unpacked = cx.dir_size(stage)
    h = hashlib.sha256()
    with open(zpath, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    entry = {
        "id": "kotlin", "name": "Kotlin",
        "desc": "Real Kotlin compiler (kotlinc %s) + OpenJDK on your phone. Coroutines included." % kver,
        "version": "%s-%s" % (kver, ident), "format": 1, "abi": "arm64-v8a",
        "file": "kotlin-arm64.zip", "size": os.path.getsize(zpath), "sha256": h.hexdigest(),
        "install_mb": int(unpacked / 1048576) + 5,
    }
    with open(os.path.join(a.out, "kotlin-entry.json"), "w") as f:
        json.dump(entry, f, indent=1)
    open(os.path.join(a.out, "pack_id.txt"), "w").write(ident)
    open(os.path.join(a.out, ".complete"), "w").write(ident)
    log("\n=== pack ready ===\n" + json.dumps(entry, indent=1))
    log("  %-28s %7.1f MB (unpacked about %d MB)" % ("kotlin-arm64.zip", os.path.getsize(zpath) / 1e6, entry["install_mb"]))


if __name__ == "__main__":
    main()
