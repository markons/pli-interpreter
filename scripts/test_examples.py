"""Golden-output regression sweep for the interpreter.

    python scripts/test_examples.py [name.pli ...] [--update] [-v]

Runs every pli/examples program (or the ones named) with `python -m pli`
using the standard stdin fixtures, and compares stdout, stderr and exit
code against tests/golden/<name>.out.  --update (re)records the goldens
from the current code.  Exit status 0 = all identical.

Unlike scripts/test_pygen.py (interpreter vs generated code), this
catches behaviour changes that hit every back end at once - it is the
safety net for refactoring interpreter.py.
"""
import glob
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EX = os.path.join(ROOT, "pli", "examples")
GOLDEN = os.path.join(ROOT, "tests", "golden")

# include member / need a live Db2 or IRIS (see CLAUDE.md)
SKIP = {"empdef.pli", "sqldemo_db2.pli", "sqldemo.pli", "dli.pli",
        "stage9sub.pli", "simple_sql_select.pli", "sqldemo_kerberos.pli"}
STDIN = {"hello.pli": "World\n", "average.pli": "3 1 2 3\n",
         "stage1.pli": "1 2\n",
         "stage2.pli": "X=1,Y=2;\nAAAABBBB  111.25\n",
         "javaext.pli": "ROW=5 COL=5;\n", "support_prompt.pli": "x\n",
         "stage7.pli": "yes\n5\n5\n"}
EXTRA = {"stage9.pli": ["stage9sub.pli"]}
PARM = {"parmdemo.pli": "HELLO FROM PARM"}
# wall-clock dependent output: dates/times/elapsed figures are masked
VOLATILE = {"support_stamp.pli", "builtins.pli", "bench.pli"}
_MASK = re.compile(r"\d")
# multitasking examples: threads print in a scheduling-dependent order,
# so lines are compared as a sorted multiset (every value still checked)
ORDER_FREE = {"stage5.pli"}


def cleanup():
    # data files the record-I/O examples create in the cwd (git-ignored,
    # but a leftover recio_master.dat would change recio.pli's output)
    for junk in glob.glob(os.path.join(ROOT, "stage4_*.dat")) + \
            glob.glob(os.path.join(ROOT, "stage9_*.dat")) + \
            glob.glob(os.path.join(ROOT, "recio_*.dat")) + \
            glob.glob(os.path.join(EX, "support_tickets_demo.sqlite")):
        os.remove(junk)


def run_one(name):
    files = [os.path.join(EX, name)] + [os.path.join(EX, x)
                                        for x in EXTRA.get(name, [])]
    cmd = [sys.executable, "-m", "pli"] + files
    if name in PARM:
        cmd += ["--parm", PARM[name]]
    cleanup()
    try:
        r = subprocess.run(cmd, cwd=ROOT, input=STDIN.get(name, ""),
                           capture_output=True, text=True, timeout=300,
                           encoding="utf-8", errors="replace")
    finally:
        cleanup()
    out = r.stdout.replace("\r\n", "\n")
    err = r.stderr.replace("\r\n", "\n")
    if name in VOLATILE:
        out, err = _MASK.sub("9", out), _MASK.sub("9", err)
    if name in ORDER_FREE:
        out = "".join(sorted(out.splitlines(True)))
    return "rc=%d\n--- stdout\n%s--- stderr\n%s" % (r.returncode, out, err)


def main(argv):
    update = "--update" in argv
    verbose = "-v" in argv
    names = [a for a in argv if not a.startswith("-")] or sorted(
        os.path.basename(p) for p in glob.glob(os.path.join(EX, "*.pli")))
    os.makedirs(GOLDEN, exist_ok=True)
    failures = 0
    for name in names:
        if name in SKIP:
            continue
        got = run_one(name)
        path = os.path.join(GOLDEN, name[:-4] + ".out")
        if update:
            with open(path, "w", encoding="utf-8", newline="\n") as f:
                f.write(got)
            print("REC  %s" % name)
            continue
        if not os.path.exists(path):
            print("MISS %-24s no golden (run with --update)" % name)
            failures += 1
            continue
        with open(path, encoding="utf-8") as f:
            want = f.read()
        if got == want:
            if verbose:
                print("ok   %s" % name)
        else:
            failures += 1
            print("FAIL %s" % name)
            if verbose:
                import difflib
                sys.stdout.writelines(difflib.unified_diff(
                    want.splitlines(True), got.splitlines(True),
                    "golden", "now", n=2))
    if not update:
        print("%s: %d failure(s)" % ("PASS" if not failures else "FAIL",
                                     failures))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
