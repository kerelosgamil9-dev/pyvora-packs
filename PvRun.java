import java.io.File;
import java.io.FileDescriptor;
import java.io.FileOutputStream;
import java.io.PrintStream;
import java.lang.reflect.InvocationTargetException;
import java.lang.reflect.Method;
import java.lang.reflect.Modifier;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Collections;
import java.util.List;

/**
 * Pyvora Kotlin runner: finds the class that has  public static void main(String[])  in the folder kotlinc wrote
 * and runs it.   usage:  PvRun <classes-folder> [preferred-class-name]
 * (the preferred name is what Kotlin calls the file class: Main.kt -> MainKt). Exit code: what the program gave
 * (System.exit / exitProcess), 1 when it ended with an exception, 3 when there is no main().
 */
public class PvRun {
    private static void walk(File root, File dir, List<String> out) {
        File[] fs = dir.listFiles();
        if (fs == null) return;
        for (File f : fs) {
            if (f.isDirectory()) { walk(root, f, out); continue; }
            String n = f.getName();
            if (!n.endsWith(".class") || n.equals("module-info.class")) continue;
            String rel = root.toURI().relativize(f.toURI()).getPath();
            out.add(rel.substring(0, rel.length() - 6).replace('/', '.'));
        }
    }

    private static Method mainOf(String name) {
        try {
            Class<?> c = Class.forName(name, false, PvRun.class.getClassLoader());
            Method m = c.getDeclaredMethod("main", String[].class);
            int md = m.getModifiers();
            if (Modifier.isStatic(md) && Modifier.isPublic(md) && m.getReturnType() == void.class) return m;
        } catch (Throwable t) { /* not a class with main */ }
        return null;
    }

    public static void main(String[] args) throws Exception {
        System.setOut(new PrintStream(new FileOutputStream(FileDescriptor.out), true, "UTF-8"));
        System.setErr(new PrintStream(new FileOutputStream(FileDescriptor.err), true, "UTF-8"));
        if (args.length < 1) { System.err.println("PvRun: no classes folder given"); System.exit(2); }
        File root = new File(args[0]);
        String hint = args.length > 1 ? args[1] : "";
        List<String> names = new ArrayList<String>();
        walk(root, root, names);
        Collections.sort(names);

        Method found = null;
        if (!hint.isEmpty() && names.contains(hint)) found = mainOf(hint);
        if (found == null) {
            // top level classes first (Foo, FooKt), nested ones (Foo$Bar) last
            List<String> order = new ArrayList<String>();
            for (String n : names) if (n.indexOf('$') < 0) order.add(n);
            for (String n : names) if (n.indexOf('$') >= 0) order.add(n);
            for (String n : order) { found = mainOf(n); if (found != null) break; }
        }
        if (found == null) {
            System.err.println("No main function found. Write  fun main() { ... }  in one of your files.");
            System.exit(3);
        }
        try {
            found.invoke(null, (Object) new String[0]);
        } catch (InvocationTargetException e) {
            Throwable t = e.getCause() != null ? e.getCause() : e;
            // the last frames are only this runner + reflection: the user does not need to see them
            StackTraceElement[] st = t.getStackTrace();
            int keep = st.length;
            while (keep > 0) {
                String cn = st[keep - 1].getClassName();
                if (cn.equals("PvRun") || cn.startsWith("jdk.internal.reflect.") || cn.startsWith("java.lang.reflect.")
                        || cn.startsWith("sun.reflect.")) keep--;
                else break;
            }
            if (keep < st.length) t.setStackTrace(java.util.Arrays.copyOf(st, keep));
            System.err.print("Exception in thread \"main\" ");
            t.printStackTrace();
            System.out.flush();
            System.exit(1);
        }
    }
}
