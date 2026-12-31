"""Cheapest run-time reads for the installer-programming screens (GC2E bench image and GC2 1.19.4).

Tables are keyed by SCREEN CLASS NAME.  Every decode function is pure: bytes in, text out, and
None ("unknown") for anything that is not the layout proven from the code.  Nothing here reads a panel.

    IMG = Image(image_bytes, FACTS["gc2e"], strings)   # strings: callable id -> text or None
                                                       # e.g. lambda i: fw.strings[i - fw.string_bias]
"""
import struct

# ---------------------------------------------------------------------------------------------
# per-image facts.  `delta`: run-time address of .data minus file offset (fw.ram_delta).
# question_table is where record i has the word i at +0x10; see find_question_table().
# ---------------------------------------------------------------------------------------------
FACTS = {
    "gc2e": dict(nav=0x01670A34, delta=0x01224F90, question_table=0x01656BA4, questions=150,
                 goto_record=0x01656610,
                 # option tables the firmware rewrites at run time (question_applicable):
                 mutable_options=(0x016594B4, 0x01656290),
                 # questions 83b/83c and the technician id share their parent's Q number
                 same_number=(2, 124, 125), ip_padded=False,
                 vt=dict(InstallerKeypadScreen=0x01655FFC, PegEditField=0x016612D4, PegPrompt=0x0164CA60,
                         NumericEditor=0x0165588C, ListEditor=0x01655904, PhraseEditor=0x0165597C,
                         IpV4Editor=0x016559F4)),
    "gc2": dict(nav=0x01641668, delta=0x011B3F90, question_table=0x01627804, questions=148,
                goto_record=0x0162724C, mutable_options=(0x0162A09C,), same_number=(2, 123, 124),
                ip_padded=True,
                vt=dict(InstallerKeypadScreen=0x01626C70, PegEditField=0x01631A94, PegPrompt=0x0161E710,
                        NumericEditor=0x01626500, ListEditor=0x01626578, PhraseEditor=0x016265F0,
                        IpV4Editor=0x01626668)),
}
RECORD = 0x3C                 # one question record
#: record fields (all u32): +00 title string id, +04 config id, +08 keypad type, +0C editor kind,
#: +10 record number, +14 previous, +18 next, +1C parent, +20 first sub-question, +24/28 flags,
#: +2C min, +30 max, +34 current index (parents only), +38 option table

# ---------------------------------------------------------------------------------------------
# InstallerKeypadScreen
# ---------------------------------------------------------------------------------------------
#: (member offset, length) of the one read that says everything about the screen itself
KEYPAD_STATE = (0x9C, 0x24)
#: design-time widget index -> what fills it
KEYPAD_WIDGETS = {82: "title", 40: "entry", 52: "goto_label"}
#: editor object read: 0x60 covers every editor's fields.  The edit field's text buffer often follows
#: at +0x30, but not always (the Q44 capture), so never take the text from here: use text_header().
KEYPAD_EDITOR = (0x00, 0x60)
FIELD_HEADER = (0x50, 0x20)   # of the PegEditField / PegPrompt: vtable +50, text +58, length+1 +60

#: child ids shown for every question, whatever its type (nothing ever hides these)
KEYPAD_ALWAYS = frozenset((16, 17, 18, 19, 26))
#: child ids shown per keypad type (record +08)
KEYPAD_BY_TYPE = {0: (27, 32, 28), 1: (31, 28), 2: (40, 28), 3: (28,), 4: (35, 28), 5: (), 6: (28,),
                  7: (33, 34, 28), 8: (28, 31), 9: (), 10: (28,), 11: ()}
_D = (3, 4, 2, 10, 5, 6, 20, 9, 8, 7)
#: child ids shown per keypad mode (screen +AC; the shift keys change it without changing the question)
KEYPAD_BY_MODE = {1: _D, 2: _D + (25,), 3: _D + (25, 36), 4: (3, 1, 11, 13, 15, 12, 14, 22, 23, 25, 36, 24),
                  5: (3, 11, 13, 15, 12, 14, 25, 36, 24), 6: _D + (38, 37, 39), 7: _D + (25, 21), 8: (22,), 9: ()}
#: every id the firmware shows or hides here; anything else on the screen is left as designed
KEYPAD_IDS = frozenset(range(1, 41))

SENSOR_PARENT = {"RF sensor": 0, "wired sensor": 1, "fob": 2, "RF keypad": 3}


def _u32(b, o=0):
    return struct.unpack_from("<I", b, o)[0]


def _utf16(b, o=0, cap=256):
    """NUL-terminated UTF-16LE at b[o:]; None when it does not end inside b."""
    e = o
    while e + 2 <= len(b) and (e - o) // 2 < cap:
        if b[e] == 0 and b[e + 1] == 0:
            try:
                return b[o:e].decode("utf-16-le")
            except UnicodeDecodeError:
                return None
        e += 2
    return None


def find_question_table(data, delta, lo=0x400000, hi=0x500000):
    """(run-time address, count) of the question table, from the image alone.  Its records are 60
    bytes and carry their own number at +0x10.  None unless exactly one run of 100+ is found."""
    hits, a = [], lo
    while a < hi:
        n = 0
        while a + n*RECORD + RECORD <= len(data) and _u32(data, a + n*RECORD + 0x10) == n:
            n += 1
        if n >= 100:
            hits.append((a + delta, n)); a += n*RECORD
        else:
            a += 4
    return hits[0] if len(hits) == 1 else None


class Image(object):
    """What the decoders need from the firmware image: option labels, strings, the question order."""

    def __init__(self, data, facts, string, delta=None):
        self.data, self.f, self.string = data, facts, string
        self.delta = delta if delta is not None else facts["delta"]
        t = facts["question_table"] - self.delta
        self.numbers, i, n = {}, 1, 0
        while i and i not in self.numbers and i < facts["questions"]:
            self.numbers[i] = n; n += 1
            i = _u32(data, t + i*RECORD + 0x18)
        self.groups = {}                   # parent record -> words in front of its sub-questions' titles
        for i in range(1, facts["questions"]):
            s = string(_u32(data, t + i*RECORD)) or ""
            if s.endswith(" #") and s[:-2] in SENSOR_PARENT:
                self.groups[i] = s[:-2]
        self.mutable = {x for x in facts["mutable_options"] if x}
        for i in range(1, facts["questions"]):      # the radio-modem supplier list, by its question
            if string(_u32(data, t + i*RECORD)) == "radio modem supplier":
                self.mutable.add(_u32(data, t + i*RECORD + 0x38))

    def record_number(self, ptr):
        n, r = divmod(ptr - self.f["question_table"], RECORD)
        return n if not r and 0 < n < self.f["questions"] else None

    def flash_text(self, ptr):
        return _utf16(self.data, ptr) if ptr and ptr + 2 <= len(self.data) else None

    def option(self, table, index, live=None):
        """(label, text or None) of one option.  text None: the panel composes it (a sensor's name).
        `live`: the option table's own bytes, required for the tables the firmware rewrites."""
        o = index * 12
        if live is not None:
            row = live[o:o + 12]
        elif table in self.mutable:
            return None
        else:
            a = table - self.delta + o
            row = self.data[a:a + 12] if 0 < a < len(self.data) else b""
        if len(row) < 12:
            return None
        label, sid, fn = struct.unpack("<3I", row)
        label = self.flash_text(label)
        if label is None or not label.isdigit():
            return None
        if fn:
            return label, None
        text = self.string(sid)
        return None if text is None else (label, text)


def keypad_state(b):
    """KEYPAD_STATE bytes -> dict, or None."""
    if b is None or len(b) < 0x24:
        return None
    w = struct.unpack("<9I", b[:0x24])
    d = dict(field=w[0], goto_button=w[1], title=w[2], mode=w[4], editor=w[5], previous=w[6], record=w[7], goto=w[8])
    return d if d["goto"] in (0, 1) and 1 <= d["mode"] <= 9 else None


def record_reads(img, state, record=None):
    """[(address, length)] still needed for the title: the live record, and, once that is known, the
    number of the sensor/fob/keypad a sub-question belongs to and any run-time option table."""
    if record is None:
        return [(state["record"], RECORD)]
    out, parent = [], _u32(record, 0x1C)
    if parent in img.groups:
        out.append((img.f["question_table"] + parent*RECORD + 0x34, 4))
    if _u32(record, 0x0C) == 3 and _u32(record, 0x38) in img.mutable:
        out.append((_u32(record, 0x38), 12*(_u32(record, 0x30) - _u32(record, 0x2C) + 1)))
    return out


def keypad_title(img, state, record, editor, parent_index=None, options=None):
    """The exact title.  `record`: 0x3C live bytes at state['record'];  `editor`: the editor object
    (only its read-only flag is used);  `parent_index`: the word at the parent's record +0x34;
    `options`: live option table when record_reads() asked for it."""
    if record is None or editor is None or len(record) < RECORD or len(editor) < 6:
        return None
    sid, _, _, kind, num, _, _, parent, _, _, _, lo, hi, _, table = struct.unpack("<15I", record[:RECORD])
    name = img.string(sid)
    if name is None:
        return None
    if state["goto"]:
        if state["record"] != img.f["goto_record"]:
            return None
        head = ""
    else:
        if img.record_number(state["record"]) != num:
            return None
        if parent == 0 or num in img.f["same_number"]:
            q = img.numbers.get(parent or num)
            if q is None:
                return None
            head = "Q%d: " % q
        else:
            head = "Q: "
        if parent in img.groups:
            if parent_index is None or parent_index > 73:
                return None
            n = parent_index + 1
            if img.groups[parent] == "RF sensor" and parent_index >= 48:
                n = parent_index + 15
            name = "%s %d %s" % (img.groups[parent], n, name)
    if editor[5]:
        return head + name + " (read-only)"
    if kind == 1:
        return "%sEnter %s (%d-%d)" % (head, name, lo, hi)
    if kind == 2:
        r = "(%d digits)" % lo if lo == hi else "(%d-%d digits)" % (lo, hi)
        return "%sEnter %s %s" % (head, name, r)
    if kind == 3:
        out = "%sSelect %s" % (head, name)
        if not 0 <= hi - lo < 256:
            return None
        a, b = img.option(table, 0, options), img.option(table, hi - lo, options)
        if a is None or b is None:
            return None
        if int(b[0]) - int(a[0]) == hi - lo:          # only when the labels count up without gaps
            out += " (%s to %s)" % (a[0], b[0])
        if num == 3:
            out += " (1-48, 63-74)"
        return out
    if kind == 4:
        return "%sConstruct %s" % (head, name)
    if kind in (5, 6):
        return "%sEnter %s" % (head, name)
    return None


def option_read(img, editor):
    """[(address, 12)] when the entry shows an option of a run-time table, else []."""
    if len(editor) >= 0x28 and _u32(editor, 8) == img.f["vt"]["ListEditor"] and _u32(editor, 0x18) in img.mutable:
        return [(_u32(editor, 0x18) + 12*_u32(editor, 0x1C), 12)]
    return []


def keypad_entry(img, state, editor, words=None, option_row=None):
    """The answer text from the editor object alone, or None when the edit field itself must be read
    (a value being typed, or a sensor's own name).  `words`: voice vocabulary (voice_words())."""
    if editor is None or len(editor) < 0x28 or _u32(editor) != state["field"]:
        return None
    vt, v = _u32(editor, 8), img.f["vt"]
    if vt == v["ListEditor"]:
        typed = _utf16(editor[:0x18], 0x0C)
        if typed is None:
            return None
        if typed:
            return typed if typed.isdigit() else None
        table, index, count = _u32(editor, 0x18), _u32(editor, 0x1C), _u32(editor, 0x24)
        if index >= count or count > 256:
            return None
        if option_row is not None:
            o = img.option(0, 0, option_row)
        else:
            o = img.option(table, index)
        return "(%s) %s" % o if o and o[1] is not None else None
    if vt == v["NumericEditor"]:
        return _utf16(editor, 0x1A) if editor[0x19] == 1 else None    # still the value it opened with
    if vt == v["IpV4Editor"]:
        if img.f["ip_padded"]:                    # GC2: 192.168.001.001; all zero may also be "not set
            if not any(editor[0x18:0x1C]):        # yet", an empty field, so read the field then
                return None
            return ".".join("%03d" % x for x in editor[0x18:0x1C])
        return ".".join("%d" % x for x in editor[0x18:0x1C] if x)      # GC2E drops zero octets
    if vt == v["PhraseEditor"] and words and len(editor) >= 0x54:
        n = _u32(editor, 0x48)
        ix = [_u32(editor, 0x18 + 4*i) for i in range(n)] if n <= 5 else [len(words)]
        return " ".join(words[i] for i in ix) if all(i < len(words) for i in ix) else None
    return None


def text_header(b, vtable):
    """FIELD_HEADER bytes -> (text address, bytes to read), or None when it is not that widget."""
    if b is None or len(b) < 0x14 or _u32(b) != vtable:
        return None
    p, n = _u32(b, 8), struct.unpack_from("<H", b, 0x10)[0]
    return (p, 2*n) if 0x01000000 <= p < 0x02000000 and 1 <= n <= 200 else None


def field_text(b, header):
    """The buffer named by text_header(): exact length and terminator, else None."""
    if b is None or header is None or len(b) < header[1]:
        return None
    t = _utf16(b[:header[1]])
    return t if t is not None and 2*(len(t) + 1) == header[1] else None


def entry_from_field(img, state, editor, text):
    """Accept the edit field's text; a list answer must agree with the editor's own index."""
    if text is None or editor is None or len(editor) < 0x28:
        return None
    if _u32(editor, 8) == img.f["vt"]["ListEditor"] and not struct.unpack_from("<H", editor, 0x0C)[0]:
        o = img.option(_u32(editor, 0x18), _u32(editor, 0x1C))
        if o and not text.startswith("(%s) " % o[0]):
            return None
    return text


def keypad_visible(img, state, record):
    """The set of child ids shown, exactly as SetQuestion leaves them; None if unknown.
    Hidden = KEYPAD_IDS minus this.  Not valid while a dialog is up (nav +4 non-zero)."""
    if state is None or record is None or len(record) < RECORD:
        return None
    typ, num, parent = _u32(record, 8), _u32(record, 0x10), _u32(record, 0x1C)
    if typ not in KEYPAD_BY_TYPE or state["mode"] not in KEYPAD_BY_MODE:
        return None
    end = parent == 0 or num in img.f["same_number"] or typ == 11
    return KEYPAD_ALWAYS | set(KEYPAD_BY_TYPE[typ]) | set(KEYPAD_BY_MODE[state["mode"]]) | {30 if end else 29}


def goto_label(state):
    return "cancel" if state["goto"] else "go to"


def voice_words(data, count=0x11D):
    """The voice vocabulary, in the order PhraseEditor indexes it: consecutive UTF-16 strings in flash."""
    a = data.find("abort\0ac\0access\0".encode("utf-16-le"))
    if a < 0:
        return None
    out = []
    while len(out) < count:
        t = _utf16(data, a, 64)
        if t is None:
            return None
        out.append(t); a += 2*len(t) + 2
        a += a % 2
    return tuple(out)


# ---------------------------------------------------------------------------------------------
# the other screens reached from installer programming.  Member offsets are the same in both images,
# except InstallerToolboxScreen2: see "gc2".
# ---------------------------------------------------------------------------------------------
WIDGET_FLAGS = 0x44           # u32; bit 0 = shown.  A dialog on top clears it on everything below.
WIDGET_TEXT = (0x50, 0x14)    # vtable +50, text pointer +58, length+1 +60 -> text_header()
ROW_PARTS = (0x9C, 0x08)      # AttributeControl: label PegPrompt, value PegPrompt
STATUS_ROW = (0x9C, 0x04)     # SystemStatusControl: its PegPrompt

#: state: (member offset, length) of the one read of the screen object.  buttons: member -> child id
#: (read WIDGET_FLAGS of each to know which are shown).  texts: member -> what it is.
#: rows: (member of row 0, how many, kind).
OTHER_SCREENS = {
    "ProgrammingSummaryScreen": dict(
        state=(0x9C, 0x3C), title="Summary of System Configuration", scroll=0xD4, rows=(0xB4, 8, "attribute"),
        buttons={0x9C: 2, 0xA0: 3, 0xA8: 5}, always=(1, 4)),
    "DeviceSummaryScreen": dict(
        state=(0x9C, 0x48), title="summary_title()", scroll=0xDC, rows=(0xBC, 8, "attribute"),
        buttons={0x9C: 1, 0xA0: 2, 0xA4: 3, 0xA8: 4, 0xAC: 7}, always=(5, 6), title_control=0xB4),
    "InstallerToolboxScreen": dict(
        state=(0x9C, 0x18), title_control=0xB0, buttons={0x9C: 1, 0xA8: 9, 0xAC: 10}, always=(2, 5, 6, 8),
        texts={0xA0: "radio status", 0xA4: "sounder"}),
    "InstallerToolboxScreen2": dict(
        state=(0x9C, 0x20), title_control=0xB8, always=(2,),
        buttons={0x9C: 1, 0xA0: 3, 0xA4: 4, 0xA8: 5, 0xAC: 6, 0xB0: 7, 0xB4: 8},
        gc2=dict(state=(0x9C, 0x1C), title_control=0xB4, buttons={0x9C: 1, 0xA0: 3, 0xA4: 4, 0xA8: 5, 0xAC: 6, 0xB0: 7})),
    "MessageDialog": dict(
        state=(0xB0, 0x1C), texts={0xC8: "title", 0xC4: "body"},
        buttons={0xB0: 1002, 0xB4: 1003, 0xB8: 1006, 0xBC: 1007, 0xC0: 1008}),
    "LearnXcvrDeviceDialog": dict(
        state=(0x9C, 0x68), title="Pair with Xcvr device", buttons={0x9C: 1002, 0xA0: 1003, 0xAC: 1, 0xB0: 2, 0xB4: 3, 0xB8: 4},
        rows=(0xC0, 4, "status"), rows2=(0xD0, 4, "attribute"), scroll=0xE0, scroll2=0xE4,
        lists=dict(status=(0xEC, 0xF0), values=(0xF8, 0xFC))),
    "LearnRFIDDialog": dict(
        state=(0x9C, 0x68), title_control=0xC0, buttons={0x9C: 1002, 0xA0: 1003, 0xAC: 1, 0xB0: 2, 0xB4: 3, 0xB8: 4, 0xBC: 5},
        rows=(0xC4, 4, "status"), rows2=(0xD4, 4, "attribute"), scroll=0xE4, scroll2=0xE8,
        lists=dict(status=(0xF0, 0xF4), values=(0xFC, 0x100))),
}
LIST_NODE = (0x00, 0x40)      # std::list node of the learn dialogs: next, previous, wstring +08, wstring +24
#: InstallerTest object (toolbox buttons 3/4/7): u8 +54 = a test is running, vtable +50
INSTALLER_TEST = {"gc2e": (0x01670FA0, 0x01655E50), "gc2": (0x01641BD0, 0x01626AC4)}
#: "end installer test" replaces "walk test" and "installer test" while a test runs


def member(name, state, offset):
    """The u32 at screen+offset out of the bytes of that screen's `state` read."""
    o = offset - OTHER_SCREENS[name]["state"][0]
    return _u32(state, o) if state is not None and 0 <= o and o + 4 <= len(state) else None


def row_pointers(name, state, key="rows"):
    """[(slot, row object)] for the rows drawn, in screen order; None if there is a hole."""
    off, n, _ = OTHER_SCREENS[name][key]
    v = [member(name, state, off + 4*i) for i in range(n)]
    if None in v:
        return None
    k = len([x for x in v if x])
    return [(i, v[i]) for i in range(k)] if all(v[:k]) and all(0x01600000 <= x < 0x01700000 for x in v[:k]) else None


def shown(flags):
    return None if flags is None or len(flags) < 4 else bool(_u32(flags) & 1)


def summary_title(img, parent, index):
    """DeviceSummaryScreen's title.  parent: record number of the open question's parent, or the
    question itself when it is one of img.groups; index: the word at that record's +0x34."""
    g = img.groups.get(parent)
    if g is None or index is None or index > 73:
        return None
    return "Summary of %s %d" % (g, index + 15 if g == "RF sensor" and index >= 48 else index + 1)


def summary_label(img, parent, length):
    """A row's label from its length alone (header +60, NUL included): the title of one of that
    device's questions plus ':'.  None when two titles are that long: then read the text."""
    t, c = img.f["question_table"] - img.delta, set()
    for i in range(1, img.f["questions"]):
        if _u32(img.data, t + i*RECORD + 0x1C) == parent:
            s = img.string(_u32(img.data, t + i*RECORD))
            if s and len(s) + 2 == length:
                c.add(s + ":")
    return c.pop() if len(c) == 1 else None


def toolbox_label(length, which):
    """InstallerToolboxScreen texts known by length+1 alone; None = read the buffer."""
    return {"sounder": {16: "disable sounder", 15: "enable sounder"},
            "radio status": {13: "radio status"},
            "title": {18: "Installer Toolbox"}}.get(which, {}).get(length)


def known_text(strings, prefix, length):
    """A long text from its first bytes: `prefix` = the first bytes of the buffer (32 is plenty),
    `length` = header +60.  Only when exactly one string of the image has that start and length and no
    printf-style string shares the start up to its first '%'; otherwise None and read it all.
    Strings that begin with '%' cannot be ruled out this way, so at least 16 characters are required."""
    if prefix is None or len(prefix) < 32 or len(prefix) >= 2*length:
        return None
    try:
        p = prefix[:len(prefix) // 2 * 2].decode("utf-16-le")
    except UnicodeDecodeError:
        return None
    hit = set()
    for s in strings:
        if not s:
            continue
        if "%" in s:
            if s[0] != "%" and p.startswith(s.split("%")[0]):
                return None
        elif len(s) + 1 == length and s.startswith(p):
            hit.add(s)
    return hit.pop() if len(hit) == 1 else None


def list_node(b):
    """LIST_NODE bytes -> dict(next, previous, texts=[...]); a text is a str, or (address, bytes) to read
    when it is longer than 7 characters.  The status list uses only the first text."""
    if b is None or len(b) < 0x40:
        return None
    out = []
    for o in (0x08, 0x24):
        n, cap = _u32(b, o + 0x14), _u32(b, o + 0x18)
        if n > cap or cap > 400:
            out.append(None)
        elif cap < 8:
            t = _utf16(b[o + 4:o + 0x14]); out.append(t if t is not None and len(t) == n else None)
        else:
            p = _u32(b, o + 4); out.append((p, 2*n + 2) if 0x01000000 <= p < 0x02000000 else None)
    return dict(next=_u32(b), previous=_u32(b, 4), texts=out)
