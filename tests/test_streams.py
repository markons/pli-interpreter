"""Tests for pli/streams.py (stream cursors) and the STREAM I/O
statements built on them.

    python tests/test_streams.py      (or: python -m unittest discover tests)

The OutStream/InStream classes are tested directly through io.StringIO;
the statement-level tests run small PL/I programs with in-memory SYSIN/
SYSPRINT and temporary FILE paths (TITLE), nothing in the cwd.
"""
import io
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pli.streams import InStream, OutStream                    # noqa: E402
from pli.values import PLICondition                            # noqa: E402
from pli.interpreter import Interpreter                        # noqa: E402


class OutStreamTests(unittest.TestCase):
    def test_column_and_lines(self):
        s = OutStream(io.StringIO())
        s.write("ab")
        self.assertEqual((s.column, s.line_no), (2, 1))
        s.write("c\nde")
        self.assertEqual((s.column, s.line_no), (2, 2))

    def test_tab_stops(self):
        s = OutStream(io.StringIO())
        s.tab(False)                   # nothing on the line: no padding
        s.write("X")
        s.tab(True)
        self.assertEqual(s.column, 24)

    def test_endpage_only_when_paged(self):
        fired = []
        plain = OutStream(io.StringIO(), "F")
        plain.page_size = 2
        plain.on_endpage = fired.append
        plain.newline(5)
        self.assertEqual(fired, [])
        paged = OutStream(io.StringIO(), "P", paged=True)
        paged.page_size = 2
        paged.on_endpage = fired.append
        paged.newline(5)
        self.assertEqual(len(fired), 2)
        self.assertIs(fired[0], paged)

    def test_endpage_not_reentered(self):
        s = OutStream(io.StringIO(), paged=True)
        s.page_size = 1
        calls = []

        def unit(stream):
            calls.append(1)
            stream.newline(3)          # writing inside the ON-unit
        s.on_endpage = unit
        s.newline(2)
        self.assertEqual(len(calls), 2)


class InStreamTests(unittest.TestCase):
    def test_tokens_across_lines_and_commas(self):
        s = InStream(io.StringIO("1,2\n\n 3\n"))
        self.assertEqual([s.next_token() for _ in range(3)], ["1", "2", "3"])
        with self.assertRaises(PLICondition) as cm:
            s.next_token()
        self.assertEqual((cm.exception.name, cm.exception.qual),
                         ("ENDFILE", "SYSIN"))

    def test_bom_stripped(self):
        s = InStream(io.StringIO(chr(0xFEFF) + "7\n"))
        self.assertEqual(s.next_token(), "7")

    def test_read_chars_and_skip_to(self):
        s = InStream(io.StringIO("ABCDEFGH\nXYZ\n"))
        self.assertEqual(s.read_chars(3), "ABC")
        s.skip_to(5)
        self.assertEqual(s.read_chars(2), "FG")
        s.skip_to(1)                   # behind the position: next line
        self.assertEqual(s.read_chars(2), "YZ")

    def test_string_source_exhausts_with_error(self):
        s = InStream.from_string("A B")
        self.assertEqual([s.next_token(), s.next_token()], ["A", "B"])
        with self.assertRaises(PLICondition) as cm:
            s.next_token()
        self.assertEqual(cm.exception.name, "ERROR")

    def test_echo_and_before_read(self):
        seen, flushed = [], []
        s = InStream(io.StringIO("5"))
        s.echo, s.before_read = seen.append, lambda: flushed.append(1)
        self.assertEqual(s.next_token(), "5")
        self.assertEqual((seen, flushed), (["5\n"], [1]))

    def test_data_text(self):
        s = InStream(io.StringIO("X=1,\nY=2; junk\n"))
        self.assertEqual(s.read_data_text(), "X=1,\nY=2")


def run(source, stdin=""):
    out = io.StringIO()
    Interpreter(stdin=io.StringIO(stdin), stdout=out).run_multi([(source, ".")])
    return out.getvalue()


class StatementTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="pli_streams_")
        self.path = os.path.join(self.dir, "f.txt").replace("\\", "/")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_put_file_does_not_page_sysprint(self):
        # regression: PUT FILE lines were counted on SYSPRINT's page, so
        # LINENO moved and SYSPRINT's ENDPAGE fired for file output
        out = run("""
T: PROC OPTIONS(MAIN);
   DCL F FILE STREAM OUTPUT;
   DCL I FIXED BIN;
   OPEN FILE(SYSPRINT) PAGESIZE(5);
   ON ENDPAGE(SYSPRINT) PUT LIST('ENDPAGE!');
   OPEN FILE(F) TITLE('%s');
   DO I = 1 TO 20;
      PUT FILE(F) SKIP LIST(I);
   END;
   CLOSE FILE(F);
   PUT LIST('LINENO', LINENO);
END T;
""" % self.path)
        self.assertNotIn("ENDPAGE!", out)
        self.assertEqual(out.split(), ["LINENO", "1"])
        # on the old code the SYSPRINT ON-unit fired 4x and its output
        # landed IN THE DATA FILE (stdout was swapped to F at the time)
        with open(self.path) as h:
            self.assertEqual(h.read().split(),
                             [str(i) for i in range(1, 21)])

    def test_sysprint_endpage_still_fires(self):
        out = run("""
T: PROC OPTIONS(MAIN);
   DCL I FIXED BIN;
   OPEN FILE(SYSPRINT) PAGESIZE(3);
   ON ENDPAGE(SYSPRINT) PUT LIST('EP');
   DO I = 1 TO 4;
      PUT SKIP LIST(I);
   END;
END T;
""")
        self.assertEqual(out.split().count("EP"), 1)

    def test_file_round_trip_list_and_edit(self):
        out = run("""
T: PROC OPTIONS(MAIN);
   DCL F FILE STREAM;
   DCL (A, B) FIXED BIN, S CHAR(3);
   OPEN FILE(F) OUTPUT TITLE('%s');
   PUT FILE(F) LIST(11, 22);
   PUT FILE(F) SKIP EDIT('ABC', 'XY') (A(3), COL(8), A(2));
   CLOSE FILE(F);
   OPEN FILE(F) INPUT TITLE('%s');
   GET FILE(F) LIST(A, B);
   GET FILE(F) SKIP EDIT(S) (A(3));
   PUT LIST(A + B, S);
   GET FILE(F) EDIT(S) (COL(8), A(2));
   PUT LIST(S);
   CLOSE FILE(F);
END T;
""" % (self.path, self.path))
        self.assertEqual(out.split(), ["33", "ABC", "XY"])
        with open(self.path) as h:
            self.assertEqual(h.read().splitlines()[1], "ABC    XY")

    def test_file_and_sysin_cursors_independent(self):
        with open(self.path, "w") as h:
            h.write("100 200\n")
        out = run("""
T: PROC OPTIONS(MAIN);
   DCL F FILE STREAM INPUT;
   DCL (A, B, C, D) FIXED BIN;
   OPEN FILE(F) TITLE('%s');
   GET LIST(A);
   GET FILE(F) LIST(B);
   GET LIST(C);
   GET FILE(F) LIST(D);
   PUT LIST(A, B, C, D);
END T;
""" % self.path, stdin="1 2\n")
        self.assertEqual(out.split(), ["1", "100", "2", "200"])

    def test_get_file_endfile_names_the_file(self):
        with open(self.path, "w") as h:
            h.write("")
        out = run("""
T: PROC OPTIONS(MAIN);
   DCL F FILE STREAM INPUT;
   DCL A FIXED BIN;
   ON ENDFILE(F) BEGIN; PUT LIST('EOF ON F'); GOTO DONE; END;
   OPEN FILE(F) TITLE('%s');
   GET FILE(F) LIST(A);
DONE: ;
END T;
""" % self.path)
        self.assertEqual(out.strip(), "EOF ON F")

    def test_put_string_does_not_move_sysprint(self):
        out = run("""
T: PROC OPTIONS(MAIN);
   DCL S CHAR(30) VARYING;
   PUT LIST('A');
   PUT STRING(S) LIST('X', 'Y');
   PUT LIST('B');
   PUT SKIP LIST(S);
END T;
""")
        lines = out.splitlines()
        self.assertEqual(lines[0], "A" + " " * 23 + "B")
        self.assertEqual(lines[1], "X" + " " * 23 + "Y")

    def test_get_copy_echoes(self):
        out = run("""
T: PROC OPTIONS(MAIN);
   DCL A FIXED BIN;
   GET LIST(A) COPY;
   PUT SKIP LIST(A * 2);
END T;
""", stdin="21\n")
        self.assertEqual(out.split(), ["21", "42"])


if __name__ == "__main__":
    unittest.main()
