/*
 * pvjava - a tiny "java" launcher for the Pyvora Kotlin pack.
 *
 * Why it exists: the normal `java` program finds its runtime folder from /proc/self/exe. Android 10+ does not let an app start
 * a program from its own data folder, so the app has to start it as  /system/bin/linker64 <program>  and then /proc/self/exe
 * is the linker, not the program: the normal launcher cannot find libjvm.so. This launcher gets the runtime folder from the
 * command line instead and starts the JVM itself (JNI invocation API, the same thing the real launcher does).
 *
 * usage:  pvjava <jre-home> [-Jvm-option ...] -cp <classpath> <main.Class> [program arguments ...]
 *   every argument that starts with -J is a JVM option (without the -J), e.g.  -J-Xmx512m  -J-Dfoo=bar
 *   the first argument that does not start with -J and is not -cp is the main class; the rest goes to main(String[]).
 */
#include <dlfcn.h>
#include <jni.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef jint (JNICALL *CreateJavaVM_t)(JavaVM **, void **, void *);

static struct {
    const char *jre;
    char *cp;
    char **jvmopts;
    int njvmopts;
    const char *mainclass;
    int argc;
    char **argv;
    int rc;
} G;

static void *java_main(void *unused) {
    (void)unused;
    char path[4096];
    snprintf(path, sizeof path, "%s/lib/server/libjvm.so", G.jre);
    void *h = dlopen(path, RTLD_NOW | RTLD_GLOBAL);
    if (!h) { fprintf(stderr, "pvjava: cannot load %s: %s\n", path, dlerror()); G.rc = 2; return NULL; }
    CreateJavaVM_t create = (CreateJavaVM_t)dlsym(h, "JNI_CreateJavaVM");
    if (!create) { fprintf(stderr, "pvjava: JNI_CreateJavaVM not found in libjvm.so\n"); G.rc = 2; return NULL; }

    JavaVMOption *opt = (JavaVMOption *)calloc((size_t)G.njvmopts + 2, sizeof *opt);
    int n = 0;
    char cpopt[8192];
    snprintf(cpopt, sizeof cpopt, "-Djava.class.path=%s", G.cp ? G.cp : ".");
    opt[n++].optionString = cpopt;
    for (int i = 0; i < G.njvmopts; i++) opt[n++].optionString = G.jvmopts[i];

    JavaVMInitArgs args;
    memset(&args, 0, sizeof args);
    args.version = JNI_VERSION_1_8;
    args.nOptions = n;
    args.options = opt;
    args.ignoreUnrecognized = JNI_TRUE;

    JavaVM *vm = NULL;
    JNIEnv *env = NULL;
    jint r = create(&vm, (void **)&env, &args);
    if (r != JNI_OK) { fprintf(stderr, "pvjava: JNI_CreateJavaVM failed (%d)\n", (int)r); G.rc = 2; return NULL; }

    char cname[1024];
    strncpy(cname, G.mainclass, sizeof cname - 1);
    cname[sizeof cname - 1] = 0;
    for (char *p = cname; *p; p++) if (*p == '.') *p = '/';

    jclass cls = (*env)->FindClass(env, cname);
    if (!cls) {
        fprintf(stderr, "Error: Could not find or load main class %s\n", G.mainclass);
        (*env)->ExceptionDescribe(env);
        G.rc = 1; goto done;
    }
    jmethodID mid = (*env)->GetStaticMethodID(env, cls, "main", "([Ljava/lang/String;)V");
    if (!mid) {
        fprintf(stderr, "Error: Main method not found in class %s\n", G.mainclass);
        (*env)->ExceptionClear(env);
        G.rc = 1; goto done;
    }
    jclass scls = (*env)->FindClass(env, "java/lang/String");
    jobjectArray jargs = (*env)->NewObjectArray(env, G.argc, scls, NULL);
    for (int i = 0; i < G.argc; i++) {
        jstring s = (*env)->NewStringUTF(env, G.argv[i]);
        (*env)->SetObjectArrayElement(env, jargs, i, s);
        (*env)->DeleteLocalRef(env, s);
    }
    (*env)->CallStaticVoidMethod(env, cls, mid, jargs);
    if ((*env)->ExceptionCheck(env)) {
        (*env)->ExceptionDescribe(env);     /* prints the stack trace to stderr, like the real launcher */
        G.rc = 1;
    }
done:
    /* waits until the last non-daemon thread has finished (like the real launcher) */
    (*vm)->DetachCurrentThread(vm);
    (*vm)->DestroyJavaVM(vm);
    return NULL;
}

#ifdef __ANDROID__
/* Android turns on "heap tagging" (the top byte of every malloc pointer is a tag) for new programs. The JVM keeps pointers in
 * ways that lose that byte, and bionic then prints "Pointer tag for 0x... was truncated" and the JVM dies. The manifest switch
 * (allowNativeHeapPointerTagging) only reaches the app's own process, not a program the app starts, so the program turns the
 * tagging off itself, before anything else runs. */
#ifndef M_BIONIC_SET_HEAP_TAGGING_LEVEL
#define M_BIONIC_SET_HEAP_TAGGING_LEVEL (-204)
#endif
#endif

int main(int argc, char **argv) {
#ifdef __ANDROID__
    {   /* mallopt() is not declared for the old API level this is built for, so it is looked up by name */
        int (*mallopt_fn)(int, int) = (int (*)(int, int))dlsym(RTLD_DEFAULT, "mallopt");
        if (mallopt_fn) mallopt_fn(M_BIONIC_SET_HEAP_TAGGING_LEVEL, 0);   /* 0 = M_HEAP_TAGGING_LEVEL_NONE */
    }
#endif
    if (argc < 4) {
        fprintf(stderr, "usage: pvjava <jre-home> [-J<jvm option>]... -cp <classpath> <main.Class> [args...]\n");
        return 2;
    }
    G.jre = argv[1];
    G.jvmopts = (char **)calloc((size_t)argc, sizeof(char *));
    int i = 2;
    for (; i < argc; i++) {
        if (strncmp(argv[i], "-J", 2) == 0 && argv[i][2]) { G.jvmopts[G.njvmopts++] = argv[i] + 2; continue; }
        if ((strcmp(argv[i], "-cp") == 0 || strcmp(argv[i], "-classpath") == 0) && i + 1 < argc) { G.cp = argv[++i]; continue; }
        break;
    }
    if (i >= argc) { fprintf(stderr, "pvjava: no main class given\n"); return 2; }
    G.mainclass = argv[i++];
    G.argc = argc - i;
    G.argv = argv + i;

    /* the JVM must not run on the process' main thread: it wants a big stack (the real launcher does the same) */
    pthread_attr_t at;
    pthread_attr_init(&at);
    pthread_attr_setstacksize(&at, 16u * 1024u * 1024u);
    pthread_t th;
    if (pthread_create(&th, &at, java_main, NULL) != 0) { fprintf(stderr, "pvjava: cannot create the Java thread\n"); return 2; }
    pthread_join(th, NULL);
    fflush(stdout);
    return G.rc;
}
