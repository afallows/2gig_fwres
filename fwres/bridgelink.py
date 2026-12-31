"""The panel's console over Wi-Fi, through the ESP32 "GC2 UART Bridge".

`BridgePort` stands in for `panellink.SerialPort` (write / read / close).  The
bridge is a password-protected telnet service, not a plain wire, so this also
 * logs in, and switches the bridge to maintenance mode: outside it, typed
   commands are refused.  `finish` puts it back in monitor mode, in which it
   resumes reading the panel for Home Assistant;
 * takes the bridge's own text back out of the stream -- it echoes each typed
   line and adds "[bridge] ..." messages, either of which can land in the
   middle of a line from the panel;
 * holds the next command until the panel has echoed the last.  The bridge
   sends them at its own pace and discards what does not fit its short queue,
   and a discarded finger-up would leave a finger on the glass.

The password is used once, for the login, and is never stored or logged.
Telnet is not encrypted: anyone on the same network could read it.
"""
import collections
import re
import socket
import threading
import time

DEFAULT_PORT = 4444
CONNECT_S = 6.0
LOGIN_S = 10.0           # verifying the password is slow on the ESP32
ECHO_S = 4.0             # a command not echoed by then was sent, or never will be
MAX_UNSEEN = 5           # the bridge queues 8
HOLD_S = 0.3             # longest wait for the rest of a split-up echo
EOL_S = 0.04             # the same, when all there is so far is a line end
RELEASE_S = 12.0         # the bridge waits up to 11 s for a busy console

_NOTE = re.compile(rb"(?:\r\n|\A)\[bridge\] ([^\r\n]*)\r\n")
_NOTE_HEAD = b"\r\n[bridge] "
_NOTE_OPEN = re.compile(rb"(?:\r\n|\A)\[bridge\] [^\r\n]*\r?\Z")


class BridgeError(RuntimeError):
    pass


def split_address(text):
    """"host", "host:port" or "[v6]:port" -> (host, port)."""
    text = text.strip()
    m = (re.fullmatch(r"\[([^\]]+)\](?::(\d+))?", text)
         or re.fullmatch(r"([^:\s/]+)(?::(\d+))?", text))
    port = int(m.group(2) or DEFAULT_PORT) if m else 0
    if not 0 < port < 65536:
        raise BridgeError("That is not an address.  Use an IP address or a "
                          "name, such as 192.168.1.50.")
    return m.group(1), port


class BridgePort:
    #: extra seconds a reply may take, for the bridge's own spacing
    slack = 3.0

    def __init__(self, host, port, password, timeout=0.03):
        try:
            secret = password.encode("ascii")
        except UnicodeEncodeError:
            secret = b"\n"
        if not secret or any(not 0x20 <= c <= 0x7E for c in secret):
            raise BridgeError("Enter the bridge password (plain letters, "
                              "digits and symbols only).")
        self.notes = collections.deque()    # "[bridge] ..." messages, to show
        self._iac = b""                     # an unfinished telnet sequence
        self._buf = b""                     # received, not passed on yet
        self._buf_at = 0.0
        self._echo = collections.deque()    # (line, time) the bridge will echo
        self._unseen = collections.deque()  # (start, time) not echoed by panel
        self._tail = b""
        self._lock = threading.Lock()
        try:
            self._sock = socket.create_connection((host, port), CONNECT_S)
        except OSError as exc:
            raise BridgeError(
                "Cannot reach the bridge at %s, port %d (%s).\n\nIt must be on "
                "this network and in normal mode: Wi-Fi is off while it is in "
                "USB passthrough." % (host, port, exc)) from exc
        try:
            self._sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            self._sock.settimeout(timeout)
            self._login(secret)
        except OSError as exc:
            self.close()
            raise BridgeError("The bridge closed the connection.") from exc
        except BaseException:
            self.close()
            raise

    # ------------------------------------------------------------- login
    def _until(self, pattern, seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self._buf += self._recv()
            m = re.search(pattern, self._buf)
            if m:
                self._buf = self._buf[m.end():]
                return m
            if b"already has an active client" in self._buf:
                raise BridgeError("Something else is already connected to the "
                                  "bridge.  It accepts one connection at a time.")
        return None

    def _login(self, secret):
        # the password goes only to something that says it is the bridge
        if not self._until(rb"GC2 UART Bridge\r\nPassword: ", LOGIN_S):
            raise BridgeError("What answered there is not a GC2 UART Bridge.")
        self._sock.sendall(secret + b"\r")
        m = self._until(rb"Access granted\.\r\n|Incorrect password|Too many",
                        LOGIN_S)
        if not m:
            raise BridgeError("The bridge did not answer the login.")
        if not m.group().startswith(b"Access"):
            raise BridgeError("The bridge did not accept that password.")
        m = self._until(rb"\[bridge\] (UART ready|Waiting for)[^\r\n]*\r\n", LOGIN_S)
        if not m or m.group(1) != b"UART ready":
            raise BridgeError(
                "The bridge has not found the panel's serial speed yet.  That "
                "takes a couple of minutes after it powers up; try again then.")
        m = self._until(rb"\[bridge\] (Listen-only|Passive|Monitor|Maintenance)"
                        rb"[^\r\n]*\r\n", LOGIN_S)
        if not m or m.group(1) in (b"Listen-only", b"Passive"):
            raise BridgeError(
                "The bridge is set to listen only, so it sends nothing to the "
                "panel.  fwres leaves that setting alone; you can change it on "
                "the bridge's own console.")
        self._sock.sendall(b"/listen off\r")
        self._echo.append((b"/listen off\r\n", time.monotonic()))
        if not self._await_note("Maintenance mode enabled", LOGIN_S):
            raise BridgeError("The bridge would not switch to maintenance mode.")

    def _await_note(self, text, seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.read()
            if any(text in n for n in self.notes):
                return True
        return False

    # ----------------------------------------------------------- receiving
    def _recv(self):
        """Bytes off the socket, telnet negotiation removed."""
        try:
            data = self._sock.recv(4096)
        except socket.timeout:
            return b""
        if not data:
            raise ConnectionError("the bridge closed the connection")
        data, self._iac = self._iac + data, b""
        if b"\xff" not in data:
            return data
        out, i = bytearray(), 0
        while i < len(data):
            c = data[i]
            if c != 0xFF:
                out.append(c); i += 1; continue
            n = 2 if data[i + 1:i + 2] == b"\xff" else 3
            if len(data) < i + n and not (n == 3 and len(data) == i + 2
                                          and data[i + 1] < 0xFA):
                self._iac = data[i:]
                break
            if n == 2:
                out.append(0xFF)
            elif data[i + 1] < 0xFB:        # a two-byte command
                n = 2
            i += n
        return bytes(out)

    def read(self, size=4096):
        """Panel output; b"" when there is none.  Raises once the link is gone."""
        data = self._recv()
        now = time.monotonic()
        with self._lock:
            if data:
                self._buf += data
                self._buf_at = now
            out = self._filter(now)
            if out:
                self._note_echo(out, now)
        return out

    def _filter(self, now):
        while self._echo and now - self._echo[0][1] > ECHO_S:
            self._echo.popleft()
        for k, (line, _t) in enumerate(self._echo):
            at = self._buf.find(line)
            if at >= 0:
                self._buf = self._buf[:at] + self._buf[at + len(line):]
                for _ in range(k + 1):
                    self._echo.popleft()
                return self._filter(now)

        def note(m):
            self.notes.append(m.group(1).decode("latin1"))
            return b""
        self._buf = _NOTE.sub(note, self._buf)
        keep = len(self._buf)
        if now - self._buf_at < HOLD_S:     # may be half of one: wait a moment
            m = _NOTE_OPEN.search(self._buf)
            if m:
                keep = m.start()
            if self._buf and _NOTE_HEAD[2:].startswith(self._buf):
                keep = 0
            # any line end could be the start of a message, so those two
            # bytes are held only briefly
            brief = 1 if now - self._buf_at < EOL_S else 3
            heads = [(line, 1) for line, _t in self._echo] + [(_NOTE_HEAD, brief)]
            for head, least in heads:
                for n in range(min(len(head) - 1, len(self._buf)), least - 1, -1):
                    if self._buf.endswith(head[:n]):
                        keep = min(keep, len(self._buf) - n)
                        break
        out, self._buf = self._buf[:keep], self._buf[keep:]
        return out

    def _note_echo(self, out, _now):
        seen = self._tail + out
        while self._unseen:
            for k, (start, _t) in enumerate(self._unseen):
                at = seen.find(start)
                if at >= 0:
                    for _ in range(k + 1):
                        self._unseen.popleft()
                    seen = seen[at + len(start):]
                    break
            else:
                break
        self._tail = seen[-16:]

    # ------------------------------------------------------------- sending
    def tx_wait(self):
        """Seconds until the next command may be written (<= 0: now)."""
        with self._lock:
            now = time.monotonic()
            while self._unseen and now - self._unseen[0][1] > 4 * ECHO_S:
                self._unseen.popleft()
            if not self._unseen or (len(self._unseen) < MAX_UNSEEN
                                    and now - self._unseen[-1][1] > ECHO_S):
                return 0.0
        return 0.02

    def unseen(self):
        """How many commands the panel has not been seen to receive."""
        return len(self._unseen)

    def write(self, data):
        line = data.rstrip(b"\r\n")
        now = time.monotonic()
        with self._lock:
            self._echo.append((line + b"\r\n", now))
            if line.strip() and not line.startswith(b"/"):
                self._unseen.append((line[:12], now))  # "/..." is the bridge's
                self._tail = b""
        self._sock.sendall(line + b"\r")

    # ------------------------------------------------------------- closing
    def finish(self, commands=(), after=None):
        """Send `commands`, give the bridge back to Home Assistant and close,
        all in the background.  Returns the thread."""
        def work():
            try:
                if after is not None:
                    after.join(2.0)         # our reader: one at a time
                for c in commands:
                    self._settle()
                    self.write(c.encode("latin1") + b"\r")
                if commands:
                    self._settle()
                self.notes.clear()
                self.write(b"/monitor\r")
                self._await_note("Monitor mode enabled", 3.0)
            except Exception:
                pass                        # the link is gone; nothing to do
            self.close()
        t = threading.Thread(target=work, name="bridge-finish")
        t.start()                           # not a daemon: it outlives the window
        return t

    def _settle(self):
        end = time.monotonic() + RELEASE_S
        while self._unseen and time.monotonic() < end:
            self.read()

    def close(self):
        try:
            self._sock.close()
        except OSError:
            pass
