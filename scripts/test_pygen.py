"""Differential test for the PL/I -> Python generator (pli/pygen.py).

    python scripts/test_pygen.py [name.pli ...] [--keep DIR] [-v]

For every pli/examples program (or the ones named), generate Python
with pli.pygen, run it, run the same program with the interpreter
(`python -m pli`), and require identical stdout, stderr and exit code.
Also prints how much of each program was compiled vs executed by the
interpreter fallback.  Exit status 0 = all identical.
"""
import glob
import os
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EX = os.path.join(ROOT, "pli", "examples")

# same fixtures as the plain example regression (see CLAUDE.md)
SKIP = {"empdef.pli", "sqldemo_db2.pli", "sqldemo.pli", "dli.pli",
        "stage9sub.pli", "simple_sql_select.pli"}
STDIN = {"hello.pli": "World\n", "average.pli": "3 1 2 3\n",
         "stage1.pli": "1 2\n",
         "stage2.pli": "X=1,Y=2;\nAAAABBBB  111.25\n",
         "javaext.pli": "ROW=5 COL=5;\n", "support_prompt.pli": "x\n",
         "stage7.pli": "yes\n5\n5\n"}
EXTRA = {"stage9.pli": ["stage9sub.pli"]}
# output that legitimately differs run to run (wall clock)
VOLATILE = {"support_stamp.pli", "builtins.pli"}
# multitasking: threads print in a scheduling-dependent order, so the
# lines are compared as a sorted multiset (every value still checked)
ORDER_FREE = {"stage5.pli"}


def cleanup():
    for junk in glob.glob(os.path.join(ROOT, "stage4_*.dat")) + \
            glob.glob(os.path.join(ROOT, "stage9_*.dat")) + \
            glob.glob(os.path.join(ROOT, "recio_*.dat")) + \
            glob.glob(os.path.join(EX, "support_tickets_demo.sqlite")):
        os.remove(junk)


def run(cmd, stdin):
    t = time.perf_counter()
    r = subprocess.run(cmd, cwd=ROOT, input=stdin, capture_output=True,
                       text=True, timeout=120)
    return r, time.perf_counter() - t


def norm(s):
    return s.replace("\r\n", "\n")


def main(argv):
    keep = None
    verbose = "-v" in argv
    argv = [a for a in argv if a != "-v"]
    if "--keep" in argv:
        i = argv.index("--keep")
        keep = argv[i + 1]
        del argv[i:i + 2]
    names = argv or sorted(os.path.basename(p)
                           for p in glob.glob(os.path.join(EX, "*.pli")))
    out_dir = keep or tempfile.mkdtemp(prefix="pygen_")
    os.makedirs(out_dir, exist_ok=True)
    failures = 0
    for name in names:
        if name in SKIP:
            continue
        files = [os.path.join(EX, name)] + [os.path.join(EX, x)
                                            for x in EXTRA.get(name, [])]
        py = os.path.join(out_dir, name[:-4] + ".py")
        stdin = STDIN.get(name, "")
        g = subprocess.run([sys.executable, "-m", "pli.pygen"] + files +
                           ["-o", py, "--stats"], cwd=ROOT,
                           capture_output=True, text=True)
        if g.returncode != 0:
            print("FAIL %-24s generation failed: %s" % (name, g.stderr))
            failures += 1
            continue
        stats = g.stderr.strip().split(": ", 1)[-1]
        cleanup()
        a, ta = run([sys.executable, "-m", "pli"] + files, stdin)
        cleanup()
        b, tb = run([sys.executable, py], stdin)
        cleanup()
        if name in ORDER_FREE:
            same = (sorted(norm(a.stdout).splitlines()) ==
                    sorted(norm(b.stdout).splitlines()) and
                    norm(a.stderr) == norm(b.stderr) and
                    a.returncode == b.returncode)
        else:
            same = (norm(a.stdout) == norm(b.stdout) and
                    norm(a.stderr) == norm(b.stderr) and
                    a.returncode == b.returncode)
        if not same and name in VOLATILE:
            same = a.returncode == b.returncode
            tag = "ok~"
        else:
            tag = "ok " if same else "FAIL"
        if not same:
            failures += 1
        print("%s %-24s %5.2fs -> %5.2fs  %s"
              % (tag, name, ta, tb, stats))
        if not same and verbose:
            print("--- interpreter (rc %d)\n%s%s\n--- generated (rc %d)\n%s%s"
                  % (a.returncode, a.stdout, a.stderr, b.returncode,
                     b.stdout, b.stderr))
    if not keep:
        shutil.rmtree(out_dir, ignore_errors=True)
    print("%s" % ("all identical" if not failures
                  else "%d program(s) differ" % failures))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
