"""PL/I STREAM I/O cursors: one object per stream, owning its position.

    OutStream(handle, name, paged)  write / newline / flush_line / tab /
                                    new_page; column, line_no, page_size
    InStream(handle, name)          next_token / read_chars / skip /
                                    read_line / read_data_text
    InStream.from_string(text)      GET STRING source

Each SYSPRINT / FILE / STRING stream carries its own column, line and
page counters, so PUT FILE never moves SYSPRINT's LINENO and cannot fire
SYSPRINT's ENDPAGE; the interpreter just points `out` / `inp` at the
stream a statement addresses.  Conditions are raised as PLICondition;
ENDPAGE is delegated through the `on_endpage` callback because only the
interpreter knows the established ON-units.  No interpreter state here:
tests drive these classes with io.StringIO (tests/test_streams.py).
"""
import threading

from .values import PLICondition

LIST_TABS = 24  # PUT LIST tab stop interval (columns 1, 25, 49, ...)
_BOM = chr(0xFEFF)


class OutStream:
    def __init__(self, handle, name="SYSPRINT", paged=False, lock=None):
        self.handle = handle
        self.name = name
        self.paged = paged          # PRINT file: line/page accounting
        self.lock = lock or threading.RLock()
        self.column = 0             # current output column (0-based)
        self.line_no = 1            # current line on the page (LINENO)
        self.page_size = 60         # PAGESIZE
        self.on_endpage = None      # callable(stream) -> None, or None
        self._in_endpage = False

    def write(self, text):
        with self.lock:
            self.handle.write(text)
        self.line_no += text.count("\n")
        nl = text.rfind("\n")
        if nl >= 0:
            self.column = len(text) - nl - 1
        else:
            self.column += len(text)

    def newline(self, n=1):
        for _ in range(max(1, n)):
            self.write("\n")
            if self.paged and self.line_no > self.page_size and \
                    not self._in_endpage:
                self.line_no = 1          # new page either way
                if self.on_endpage is not None:
                    # dispatched inline: the interrupted PUT resumes
                    # right here after the ON-unit returns (F semantics)
                    self._in_endpage = True
                    try:
                        self.on_endpage(self)
                    finally:
                        self._in_endpage = False

    def flush_line(self):
        if self.column > 0:
            self.write("\n")

    def new_page(self):
        self.flush_line()
        self.line_no = 1

    def tab(self, wrote_data):
        """Advance to the next PUT LIST/DATA tab stop when something is
        already on the line."""
        if wrote_data or self.column > 0:
            self.write(" " * (LIST_TABS - (self.column % LIST_TABS)))

    def flush(self):
        self.handle.flush()

    def fork(self):
        """A cursor for an attached task: same channel and counters,
        own column (a task starts at column 0)."""
        twin = OutStream(self.handle, self.name, self.paged, self.lock)
        twin.line_no, twin.page_size = self.line_no, self.page_size
        twin.on_endpage = self.on_endpage
        return twin


class InStream:
    def __init__(self, handle, name="SYSIN"):
        self.handle = handle
        self.name = name
        self.tokens = []            # pending GET LIST tokens
        self.line = ""              # GET EDIT line buffer
        self.pos = 0
        self.is_string = False      # GET STRING source (no handle)
        self.before_read = None     # callable() run before blocking reads
        self.echo = None            # callable(line) for GET ... COPY

    @classmethod
    def from_string(cls, text):
        s = cls(None, "STRING")
        s.tokens = [t for t in text.replace(",", " ").split() if t]
        s.line, s.is_string = text, True
        return s

    def _exhausted(self):
        return PLICondition("ERROR", "GET STRING: source string exhausted")

    def _readline(self):
        if self.before_read is not None:
            self.before_read()
        return self.handle.readline()

    def read_line(self, what="REPLY"):
        """One raw line, bypassing the token/EDIT buffers (DISPLAY
        REPLY)."""
        line = self._readline()
        if not line:
            raise PLICondition("ENDFILE", "end of input on %s" % what,
                               qual=self.name)
        return line.lstrip(_BOM).rstrip("\r\n")

    def next_token(self):
        """Next raw GET LIST item text."""
        if self.is_string and not self.tokens:
            raise self._exhausted()
        while not self.tokens:
            line = self._readline()
            if not line:
                raise PLICondition("ENDFILE", "end of input file on GET",
                                   qual=self.name)
            line = line.lstrip(_BOM)       # BOM from Windows pipes
            if self.echo is not None:      # GET ... COPY
                self.echo(line if line.endswith("\n") else line + "\n")
            self.tokens = [t for t in line.replace(",", " ").split() if t]
        return self.tokens.pop(0)

    def read_chars(self, n):
        """Exactly n characters (GET EDIT)."""
        out = []
        got = 0
        while got < n:
            if self.pos >= len(self.line):
                if self.is_string:
                    raise self._exhausted()
                line = self._readline()
                if not line:
                    raise PLICondition("ENDFILE",
                                       "end of input file on GET EDIT",
                                       qual=self.name)
                if self.echo is not None:
                    self.echo(line if line.endswith("\n") else line + "\n")
                self.line = line.lstrip(_BOM).rstrip("\r\n")
                self.pos = 0
                continue
            take = min(n - got, len(self.line) - self.pos)
            out.append(self.line[self.pos:self.pos + take])
            self.pos += take
            got += take
        return "".join(out)

    def skip(self):
        """GET SKIP / SKIP format: drop the rest of the current line."""
        self.tokens = []
        self.line, self.pos = "", 0

    def drop_line(self):
        """SKIP format in GET EDIT: next read starts a fresh line (the
        GET LIST token buffer is kept, unlike skip())."""
        self.line, self.pos = "", 0

    def skip_to(self, col):
        """COL(n) format (col 0-based)."""
        if self.pos > col:
            self.line, self.pos = "", 0
        if self.pos < col:
            self.read_chars(col - self.pos)

    def read_data_text(self):
        """GET DATA: raw text up to (not including) the ';'."""
        text = ""
        while ";" not in text:
            line = self._readline()
            if not line:
                raise PLICondition("ENDFILE", "end of file in GET DATA",
                                   qual=self.name)
            text += line.lstrip(_BOM)
        return text[:text.index(";")]
