"""Tests for run-level plumbing of the Interpreter: cancellation, closing
external connections, password prompt reaching the preprocessor, and
per-task state of attached tasks.

    python tests/test_runtime.py      (or: python -m unittest discover tests)
"""
import io
import os
import sys
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pli.preproc                                              # noqa: E402
from pli.interpreter import (Interpreter, ProgramCancelled,     # noqa: E402
                             PLIError)


def interp(stdin=""):
    return Interpreter(stdin=io.StringIO(stdin), stdout=io.StringIO())


class Cancel(unittest.TestCase):
    def test_cancel_stops_a_loop_without_io(self):
        # regression: the IDE's Stop only took effect on the next PUT/GET,
        # so a pure compute loop could not be stopped
        it = interp()
        it.cancel_event = threading.Event()
        result = {}

        def work():
            try:
                it.run_multi([("""
T: PROC OPTIONS(MAIN);
   DCL I FIXED BIN(31) INIT(0);
   DO WHILE ('1'B);
      I = I + 1;
   END;
END T;
""", ".")])
                result["r"] = "finished"
            except ProgramCancelled:
                result["r"] = "cancelled"
        t = threading.Thread(target=work, daemon=True)
        t.start()
        t.join(0.3)
        self.assertTrue(t.is_alive())          # really looping
        it.cancel_event.set()
        t.join(5)
        self.assertFalse(t.is_alive())
        self.assertEqual(result.get("r"), "cancelled")

    def test_no_event_means_no_cancel(self):
        it = interp()
        it.run_multi([("T: PROC OPTIONS(MAIN); PUT LIST(1); END T;", ".")])
        self.assertIn("1", it.stdout.getvalue())


class FakeConn:
    closed = False

    def close(self):
        self.closed = True


class FakeBridge:
    def __init__(self):
        self.conn = FakeConn()


class CloseRuntimes(unittest.TestCase):
    def test_dli_connection_closed_on_normal_end(self):
        # regression: run_program closed the SQL runtime but never the
        # DL/I IRIS connection (it was not even kept)
        it = interp()
        bridge = FakeBridge()
        it.dlirt = bridge
        it.run_multi([("T: PROC OPTIONS(MAIN); END T;", ".")])
        self.assertTrue(bridge.conn.closed)
        self.assertIsNone(it.dlirt)

    def test_dli_connection_closed_on_error(self):
        it = interp()
        bridge = FakeBridge()
        it.dlirt = bridge
        with self.assertRaises(PLIError):
            it.run_multi([("""
T: PROC OPTIONS(MAIN);
   DCL A(2) FIXED BIN;
   A(3) = 1;
END T;
""", ".")])
        self.assertTrue(bridge.conn.closed)


class PasswordPrompt(unittest.TestCase):
    def test_run_passes_instance_prompt_to_preprocessor(self):
        # regression: expand_source called preprocess() without the
        # prompt, so the IDE's dialog never reached the run-time
        # %INCLUDE DB2 fallback (only the IDE's compile pass had it)
        seen = {}
        orig = pli.preproc.preprocess

        def spy(text, include_dir=".", password_prompt=None):
            seen["prompt"] = password_prompt
            return orig(text, include_dir, password_prompt)
        it = interp()

        def dialog(prompt):
            return "secret"
        it.password_prompt = dialog
        pli.preproc.preprocess = spy
        try:
            it.run_multi([("T: PROC OPTIONS(MAIN); END T;", ".")])
        finally:
            pli.preproc.preprocess = orig
        self.assertIs(seen["prompt"], dialog)


class TaskState(unittest.TestCase):
    def test_task_gets_own_proc_stack_and_checked(self):
        # regression: _spawn_task copied the interpreter's __dict__, so the
        # task and its parent pushed/popped the SAME proc_stack (ONLOC)
        # and edited the same CHECK set from two threads
        parent = interp()
        parent.proc_stack.append("MAIN")
        parent.checked.add("X")
        seen = {}
        orig = Interpreter.call_procedure

        def fake(self, proc, cells):
            seen["stack"] = list(self.proc_stack)
            seen["stack_shared"] = self.proc_stack is parent.proc_stack
            seen["checked"] = set(self.checked)
            seen["checked_shared"] = self.checked is parent.checked
        Interpreter.call_procedure = fake
        try:
            parent._spawn_task(type("P", (), {"name": "W"})(), [], None)
            for t in parent.tasks:
                t.join(5)
        finally:
            Interpreter.call_procedure = orig
        self.assertEqual(seen["stack"], ["MAIN"])
        self.assertFalse(seen["stack_shared"])
        self.assertEqual(seen["checked"], {"X"})
        self.assertFalse(seen["checked_shared"])


if __name__ == "__main__":
    unittest.main()
