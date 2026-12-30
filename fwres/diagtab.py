"""fwres.diagtab - the Diagnostics tab: live panel service-port tools.

Wraps `fwres.panellink` in the explorer's UI. Everything that talks to the
panel runs on a worker thread and reports back through `root.after`, so a
120-second full-image erase never freezes the window and can be watched.

The safety rules this tab enforces, rather than merely documents:

  * a config edit is always read / erase / write / verify over the whole 4 KiB
    sector, and the pre-edit sector is written to disk *before* the erase;
  * reflashing demands the word REFLASH typed in, and refuses any image that
    carries data above 0x7B8000 (that is where the codes and Z-Wave home ID
    live, and this tool never programs it);
  * a panel-data restore is a separate path with its own strict bounds check:
    it writes only inside 0x7B8000-0x800000 (`pl.check_region_bounds`), takes
    a file of exactly the region's size or slices one out of a full 8 MiB
    dump, saves the panel's current contents to disk before the first erase,
    and verifies by reading the whole span back;
  * destructive actions are disabled unless a panel is actually connected.

Decoded values are always shown next to their raw bytes. The one-digit-per-byte
reading of a stored code is an interpretation, not a proven format -- the
golden 8 MiB dump has its config area erased, so nothing could corroborate it.
Trust the hex column; correct the stride/format here once a live read settles it.
"""

from __future__ import annotations

import os
import queue
import threading
import time
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

from fwres import panellink as pl


BAUD_CHOICES = ["115200", "57600", "38400", "19200", "9600"]

#: The captures put the whole RFLASHD session at 115200 (a 4109-byte frame
#: takes 0.352 s, i.e. ~116.7 kbps), so that is the default. 9600 is offered
#: because service documentation commonly quotes it and hardware varies.
DEFAULT_BAUD = "115200"


def _autowrap(label: ttk.Label) -> None:
    """Keep a Label's wraplength tied to its own width.

    Local rather than imported from fwres.app: app.py imports this module, so
    reaching back into it would be a circular import.
    """
    def on_configure(event):
        want = max(120, event.width - 8)
        if label.cget("wraplength") != want:
            label.configure(wraplength=want)

    label.bind("<Configure>", on_configure)


class DiagnosticsTab:
    """Owns the Diagnostics tab and the single PanelLink behind it."""

    def __init__(self, nb: ttk.Notebook, app) -> None:
        self.app = app
        self.root = app.root
        self.mono = getattr(app, "mono", ("Courier New", 9))

        self.port: pl.SerialPort | None = None
        self.link: pl.PanelLink | None = None
        self._busy = False
        self._cancel = threading.Event()
        self._events: queue.Queue = queue.Queue()

        # last values read back, so an edit never has to re-read to know what
        # it is changing
        self._panel_data = b""
        self._user_blob = b""
        #: the installer-code bytes exactly as last read, so a write can check
        #: the format already on the panel before overwriting it
        self._inst_blob = b""
        #: ADDR_CODE_LEN_FLAG as last read; None until the panel has been read
        self._code_len_flag = None
        #: 4 or 6; None when unread or when codes must not be written
        self._code_len = None

        self.frame = ttk.Frame(nb, padding=6)
        nb.add(self.frame, text="Diagnostics")

        self._build_connection()
        self._build_body()
        self._build_log()
        self._set_connected(False)
        self.root.after(80, self._drain_events)

    # ----------------------------------------------------------- construction
    def _build_connection(self) -> None:
        bar = ttk.LabelFrame(self.frame, text="Panel service port", padding=(8, 6))
        bar.pack(side="top", fill="x")

        ttk.Label(bar, text="Port:").grid(row=0, column=0, sticky="w")
        self.port_var = tk.StringVar()
        self.port_box = ttk.Combobox(bar, textvariable=self.port_var, width=30,
                                     state="readonly")
        self.port_box.grid(row=0, column=1, padx=(4, 4), sticky="w")
        ttk.Button(bar, text="Refresh", width=8,
                   command=self.refresh_ports).grid(row=0, column=2)

        ttk.Label(bar, text="Baud:").grid(row=0, column=3, padx=(12, 0), sticky="w")
        self.baud_var = tk.StringVar(value=DEFAULT_BAUD)
        ttk.Combobox(bar, textvariable=self.baud_var, width=8, state="readonly",
                     values=BAUD_CHOICES).grid(row=0, column=4, padx=(4, 4))

        self.connect_btn = ttk.Button(bar, text="Connect", width=12,
                                      command=self.toggle_connect)
        self.connect_btn.grid(row=0, column=5, padx=(12, 4))
        self.cancel_btn = ttk.Button(bar, text="Stop", width=7, state="disabled",
                                     command=lambda: self._cancel.set())
        self.cancel_btn.grid(row=0, column=6)

        self.conn_label = ttk.Label(
            bar, anchor="w",
            text="Not connected. Press Connect, then power-cycle the panel - "
                 "the bootloader only listens for a few seconds after reset.")
        self.conn_label.grid(row=1, column=0, columnspan=7, sticky="ew", pady=(6, 0))

        self.progress = ttk.Progressbar(bar, mode="determinate", maximum=1000)
        self.progress.grid(row=2, column=0, columnspan=7, sticky="ew", pady=(4, 0))
        bar.columnconfigure(1, weight=1)
        self.refresh_ports()

    def _build_body(self) -> None:
        pane = ttk.PanedWindow(self.frame, orient="horizontal")
        pane.pack(side="top", fill="both", expand=True, pady=(6, 4))

        left = ttk.Frame(pane)
        self._build_codes(left)
        pane.add(left, weight=3)

        right = ttk.Frame(pane)
        self._build_users(right)
        pane.add(right, weight=4)

    def _digits_only(self):
        """Entry validation: ASCII digits only, up to the panel's code length.

        Codes are stored as ASCII digits and the firmware accepts nothing else
        (see `panellink.decode_digits`), so a code field refuses anything that
        is not 0-9 as it is typed rather than letting it reach the write and
        fail there. Returns the pair that goes in `validatecommand=`.
        """
        def ok(proposed: str) -> bool:
            return (len(proposed) <= self._shown_code_len()
                    and all("0" <= c <= "9" for c in proposed))

        return (self.root.register(ok), "%P")

    def _shown_code_len(self) -> int:
        """Length to display codes at; 4 until a panel is known to use 6."""
        return self._code_len or pl.CODE_LEN_4

    def _build_codes(self, parent) -> None:
        # -- identity -------------------------------------------------------
        info = ttk.LabelFrame(parent, text="Panel", padding=(8, 6))
        info.pack(side="top", fill="x")
        self.info_text = tk.Text(info, height=7, wrap="none", font=self.mono,
                                 state="disabled")
        self.info_text.pack(side="top", fill="both", expand=True)
        self.read_all_btn = ttk.Button(info, text="Read panel info and all codes",
                                       command=self.read_everything)
        self.read_all_btn.pack(side="top", anchor="w", pady=(6, 0))

        # -- installer code -------------------------------------------------
        ic = ttk.LabelFrame(parent, text=f"Installer code  "
                                         f"(0x{pl.ADDR_INSTALLER_CODE:06X})",
                            padding=(8, 6))
        ic.pack(side="top", fill="x", pady=(8, 0))
        self.inst_raw = ttk.Label(ic, text="raw: -", font=self.mono)
        self.inst_raw.grid(row=0, column=0, columnspan=3, sticky="w")
        self.inst_dec = ttk.Label(ic, text="digits: -")
        self.inst_dec.grid(row=1, column=0, columnspan=3, sticky="w")
        ttk.Label(ic, text="New:").grid(row=2, column=0, sticky="w", pady=(6, 0))
        self.inst_var = tk.StringVar()
        ttk.Entry(ic, textvariable=self.inst_var, width=12, font=self.mono,
                  validate="key",
                  validatecommand=self._digits_only()
                  ).grid(row=2, column=1, sticky="w", pady=(6, 0))
        self.code_len_note = ttk.Label(ic, anchor="w", justify="left")
        self.code_len_note.grid(row=3, column=0, columnspan=3, sticky="w",
                                pady=(4, 0))
        self._show_code_len()
        self.inst_btn = ttk.Button(ic, text="Change installer code",
                                   command=self.change_installer)
        self.inst_btn.grid(row=2, column=2, sticky="w", padx=(6, 0), pady=(6, 0))

        # -- customer code --------------------------------------------------
        cc = ttk.LabelFrame(parent, text=f"Customer / dealer code  "
                                         f"(0x{pl.ADDR_CUSTOMER_CODE:06X}, 1 byte)",
                            padding=(8, 6))
        cc.pack(side="top", fill="x", pady=(8, 0))
        self.cust_cur = ttk.Label(cc, text="current: -", font=self.mono)
        self.cust_cur.grid(row=0, column=0, columnspan=3, sticky="w")
        ttk.Label(cc, text="New:").grid(row=1, column=0, sticky="w", pady=(6, 0))
        self.cust_var = tk.StringVar()
        self.cust_box = ttk.Combobox(
            cc, textvariable=self.cust_var, width=24, state="readonly",
            values=[f"0x{k:02X}  {v}" for k, v in sorted(pl.CUSTOMER_CODES.items())])
        self.cust_box.grid(row=1, column=1, sticky="w", pady=(6, 0))
        self.cust_btn = ttk.Button(cc, text="Change customer code",
                                   command=self.change_customer)
        self.cust_btn.grid(row=1, column=2, sticky="w", padx=(6, 0), pady=(6, 0))

        # -- sensor UART baud ----------------------------------------------
        sb = ttk.LabelFrame(parent, text=f"Sensor UART baud  "
                                         f"(0x{pl.ADDR_SENSOR_UART_BAUD:06X}, "
                                         f"{pl.LEN_SENSOR_UART_BAUD} bytes LE)",
                            padding=(8, 6))
        sb.pack(side="top", fill="x", pady=(8, 0))
        self.sbaud_cur = ttk.Label(sb, text="current: -", font=self.mono)
        self.sbaud_cur.grid(row=0, column=0, columnspan=3, sticky="w")
        ttk.Label(sb, text="New:").grid(row=1, column=0, sticky="w", pady=(6, 0))
        self.sbaud_var = tk.StringVar()
        self.sbaud_box = ttk.Combobox(
            sb, textvariable=self.sbaud_var, width=10, state="readonly",
            values=[f"{b} baud" for b in pl.SENSOR_UART_BAUDS])
        self.sbaud_box.grid(row=1, column=1, sticky="w", pady=(6, 0))
        # Default-highlight 19200 for convenience (the value the bench wants).
        self.sbaud_var.set("19200 baud")
        self.sbaud_btn = ttk.Button(sb, text="Write sensor UART baud",
                                    command=self.change_sensor_baud)
        self.sbaud_btn.grid(row=1, column=2, sticky="w", padx=(6, 0), pady=(6, 0))
        shint = ttk.Label(sb, anchor="w", justify="left", foreground="#555",
                          text="The firmware reads this as the sensor-UART default/"
                               "fallback baud and checks it against a fixed "
                               "whitelist; an invalid or blank word falls back to "
                               "115200. Only the 4 bytes at this word are changed - "
                               "the rest of the config sector is preserved.")
        shint.grid(row=2, column=0, columnspan=3, sticky="ew", pady=(4, 0))
        _autowrap(shint)

        # -- arbitrary memory read ------------------------------------------
        mem = ttk.LabelFrame(parent, text="Read memory", padding=(8, 6))
        mem.pack(side="top", fill="x", pady=(8, 0))
        ttk.Label(mem, text="Address:").grid(row=0, column=0, sticky="w")
        self.mem_addr = tk.StringVar(value="0x7F0034")
        ttk.Entry(mem, textvariable=self.mem_addr, width=12,
                  font=self.mono).grid(row=0, column=1, sticky="w", padx=(4, 8))
        ttk.Label(mem, text="Bytes:").grid(row=0, column=2, sticky="w")
        self.mem_len = tk.StringVar(value="4")
        ttk.Entry(mem, textvariable=self.mem_len, width=8,
                  font=self.mono).grid(row=0, column=3, sticky="w", padx=(4, 8))
        self.mem_btn = ttk.Button(mem, text="Read", command=self.read_address)
        self.mem_btn.grid(row=0, column=4, sticky="w")
        hint = ttk.Label(mem, anchor="w", justify="left", foreground="#555",
                         text="Bare hex is assumed (7F0034); use 0x for clarity or a "
                              "plain decimal count for length. Result is hexdumped "
                              "into the session log. Reading is always safe.")
        hint.grid(row=1, column=0, columnspan=5, sticky="ew", pady=(4, 0))
        _autowrap(hint)

        # -- backup / reflash ----------------------------------------------
        bk = ttk.LabelFrame(parent, text="Backup and firmware", padding=(8, 6))
        bk.pack(side="top", fill="x", pady=(8, 0))
        self.bk_cfg_btn = ttk.Button(
            bk, text="Back up config area (0x7F0000-0x800000)",
            command=lambda: self.backup(0x7F0000, pl.FLASH_SIZE, "config_area"))
        self.bk_cfg_btn.pack(side="top", fill="x")
        # Counterpart of the button directly above: writes back exactly what it
        # reads. Bounded to 0x7F0000-0x800000 by pl.check_region_bounds().
        self.rs_cfg_btn = ttk.Button(
            bk, text="Restore config area (0x7F0000-0x800000) from .bin...",
            command=lambda: self.restore_region("config_area"))
        self.rs_cfg_btn.pack(side="top", fill="x", pady=(2, 0))
        self.bk_img_btn = ttk.Button(
            bk, text="Back up firmware image (0x000000-0x7B8000)",
            command=lambda: self.backup(0, pl.IMAGE_SIZE, "firmware_image"))
        self.bk_img_btn.pack(side="top", fill="x", pady=(4, 0))
        self.bk_all_btn = ttk.Button(
            bk, text="Back up entire 8 MiB flash  (slow: ~2 h at 115200)",
            command=lambda: self.backup(0, pl.FLASH_SIZE, "full_8MiB"))
        self.bk_all_btn.pack(side="top", fill="x", pady=(4, 0))

        # -- the wider panel-data region ------------------------------------
        # Same span the "Write configuration data" checkbox below programs
        # (0x7B8000-0x800000), offered standalone so it can be saved and put
        # back without a firmware reflash.
        ttk.Separator(bk, orient="horizontal").pack(side="top", fill="x", pady=6)
        pdrow = ttk.Frame(bk)
        pdrow.pack(side="top", fill="x")
        self.bk_pd_btn = ttk.Button(
            pdrow, text="Back up panel data (0x7B8000-0x800000)",
            command=lambda: self.backup(pl.PANEL_DATA_START, pl.PANEL_DATA_END,
                                        "panel_data"))
        self.bk_pd_btn.pack(side="left", fill="x", expand=True)
        self.rs_pd_btn = ttk.Button(
            pdrow, text="Restore panel data from .bin...",
            command=lambda: self.restore_region("panel_data"))
        self.rs_pd_btn.pack(side="left", fill="x", expand=True, padx=(4, 0))
        pdhint = ttk.Label(
            bk, anchor="w", justify="left", foreground="#555",
            text="Restore writes ONLY inside 0x7B8000-0x800000 - never a "
                 "firmware sector. It takes a file of exactly the region's size, "
                 "or slices the region out of a full 8,388,608-byte dump; any "
                 "other size is refused rather than padded. The current contents "
                 "are saved to a file you choose before anything is erased, and "
                 "the write is verified by reading it back.")
        pdhint.pack(side="top", fill="x", pady=(2, 0))
        _autowrap(pdhint)

        ttk.Separator(bk, orient="horizontal").pack(side="top", fill="x", pady=6)
        row = ttk.Frame(bk)
        row.pack(side="top", fill="x")
        ttk.Label(row, text="Write block:").pack(side="left")
        self.block_var = tk.StringVar(value="auto")
        ttk.Combobox(row, textvariable=self.block_var, width=7, state="readonly",
                     values=["auto", "4096", "2048", "1024", "512", "256"]
                     ).pack(side="left", padx=(4, 8))
        self.test_btn = ttk.Button(row, text="Test link (safe)",
                                   command=self.test_link)
        self.test_btn.pack(side="left")
        self.write_config = tk.BooleanVar(value=False)
        ttk.Checkbutton(bk, text="Write configuration data  (0x7B8000-0x800000)",
                        variable=self.write_config,
                        command=self._config_toggled).pack(side="top", anchor="w",
                                                           pady=(6, 0))
        self.cfg_warn = ttk.Label(
            bk, anchor="w", justify="left", foreground="#7a5c00",
            text="Off: the panel-data region is left untouched (correct default). "
                 "On: overwrites touchscreen calibration, zones, users, Z-Wave "
                 "pairings and panel configuration with the contents of the image "
                 "file. Needs a full 8,388,608-byte image.")
        self.cfg_warn.pack(side="top", fill="x", pady=(2, 0))
        _autowrap(self.cfg_warn)

        self.reflash_btn = ttk.Button(bk, text="Reflash panel from .bin...",
                                      command=self.reflash)
        self.reflash_btn.pack(side="top", fill="x", pady=(4, 0))
        # Standalone reboot: sends the same BOOTLOADER_RESET the reflash tail
        # issues, so a config-only edit (e.g. the sensor-UART baud) can be
        # applied by cleanly leaving the bootloader without a whole reflash.
        self.reboot_btn = ttk.Button(bk, text="Reboot panel (exit bootloader)",
                                     command=self.reboot_panel)
        self.reboot_btn.pack(side="top", fill="x", pady=(4, 0))

    def _build_users(self, parent) -> None:
        uf = ttk.LabelFrame(parent, text=f"User codes  "
                                         f"(user_info 0x{pl.ADDR_USER_INFO:06X}, "
                                         f"{pl.USER_SLOTS} x "
                                         f"{pl.USER_REC_SIZE} bytes)",
                            padding=(8, 6))
        uf.pack(side="top", fill="both", expand=True)

        top = ttk.Frame(uf)
        top.pack(side="top", fill="x")
        # The stride is no longer a guess: the firmware addresses these records
        # as base + index*16 (`lsl #4`) in every build, so there is nothing to
        # choose. `hide_blank` now means "only slots that hold a user".
        self.hide_blank = tk.BooleanVar(value=False)
        ttk.Checkbutton(top, text="Show only slots in use",
                        variable=self.hide_blank,
                        command=self._refill_users).pack(side="left")
        self.user_count = ttk.Label(top, text="")
        self.user_count.pack(side="left", padx=(12, 0))

        body = ttk.Frame(uf)
        body.pack(side="top", fill="both", expand=True, pady=(6, 0))
        self.user_tree = ttk.Treeview(
            body, columns=("slot", "code", "en", "addr", "raw", "what"),
            show="headings", selectmode="browse")
        for col, txt, w, anc in (("slot", "User", 50, "center"),
                                 ("code", "Code", 70, "center"),
                                 ("en", "Enabled", 70, "center"),
                                 ("addr", "Address", 85, "center"),
                                 ("raw", "Raw record", 330, "w"),
                                 ("what", "State", 150, "w")):
            self.user_tree.heading(col, text=txt)
            self.user_tree.column(col, width=w, anchor=anc,
                                  stretch=(col == "raw"))
        usb = ttk.Scrollbar(body, orient="vertical", command=self.user_tree.yview)
        self.user_tree.configure(yscrollcommand=usb.set)
        self.user_tree.grid(row=0, column=0, sticky="nsew")
        usb.grid(row=0, column=1, sticky="ns")
        body.rowconfigure(0, weight=1)
        body.columnconfigure(0, weight=1)
        self.user_tree.bind("<<TreeviewSelect>>", self._on_user_select)

        edit = ttk.Frame(uf)
        edit.pack(side="top", fill="x", pady=(6, 0))
        self.user_sel = ttk.Label(edit, text="Select a user slot above",
                                  width=26)
        self.user_sel.pack(side="left")
        ttk.Label(edit, text="Code:").pack(side="left", padx=(6, 0))
        self.user_var = tk.StringVar()
        ttk.Entry(edit, textvariable=self.user_var, width=8, font=self.mono,
                  validate="key",
                  validatecommand=self._digits_only()
                  ).pack(side="left", padx=(4, 6))
        self.user_enabled = tk.BooleanVar(value=True)
        ttk.Checkbutton(edit, text="Enabled",
                        variable=self.user_enabled).pack(side="left", padx=(0, 8))
        self.user_btn = ttk.Button(edit, text="Write this user slot",
                                   command=self.change_user)
        self.user_btn.pack(side="left")
        self.user_clear_btn = ttk.Button(edit, text="Disable slot",
                                         command=self.disable_user)
        self.user_clear_btn.pack(side="left", padx=(6, 0))
        hint = ttk.Label(uf, anchor="w", justify="left", foreground="#7a5c00",
                         text=f"{pl.USER_SLOTS} slots of {pl.USER_REC_SIZE} "
                              f"bytes from 0x{pl.ADDR_USER_INFO:06X}: the code "
                              f"is 4 or 6 ASCII digits at +0x08 and "
                              f"+0x00 is the in-use flag (the firmware prints "
                              f"'NOT USED' when it is zero). Pick any free slot "
                              f"to add a user. The bytes after the code "
                              f"are left unchanged. "
                              f"Slot {pl.USER_SLOT_SPECIAL} is probably the "
                              f"duress user: the firmware gives it its own "
                              f"default code.")
        hint.pack(side="top", fill="x", pady=(6, 0))
        _autowrap(hint)

        self._build_unlock(parent)

    def _build_unlock(self, parent) -> None:
        """Debug-console unlock-code calculator (daily FNV-1a rolling code)."""
        uk = ttk.LabelFrame(parent, text="Debug console unlock code",
                            padding=(8, 6))
        uk.pack(side="top", fill="x", pady=(8, 0))

        row = ttk.Frame(uk)
        row.pack(side="top", fill="x")
        ttk.Label(row, text="Serial (0x7F0034):").pack(side="left")
        self.unlock_sn = tk.StringVar(value="0x01299905")
        ttk.Entry(row, textvariable=self.unlock_sn, width=12,
                  font=self.mono).pack(side="left", padx=(4, 6))
        self.unlock_read_btn = ttk.Button(row, text="Read from panel",
                                          command=self.read_unlock_serial)
        self.unlock_read_btn.pack(side="left")

        row2 = ttk.Frame(uk)
        row2.pack(side="top", fill="x", pady=(6, 0))
        ttk.Label(row2, text="RTC date  M:").pack(side="left")
        self.unlock_mm = tk.StringVar(value="1")
        ttk.Entry(row2, textvariable=self.unlock_mm, width=3,
                  font=self.mono).pack(side="left", padx=(2, 4))
        ttk.Label(row2, text="D:").pack(side="left")
        self.unlock_dd = tk.StringVar(value="1")
        ttk.Entry(row2, textvariable=self.unlock_dd, width=3,
                  font=self.mono).pack(side="left", padx=(2, 4))
        ttk.Label(row2, text="Y:").pack(side="left")
        self.unlock_yy = tk.StringVar(value="2005")
        ttk.Entry(row2, textvariable=self.unlock_yy, width=5,
                  font=self.mono).pack(side="left", padx=(2, 8))
        ttk.Button(row2, text="Calculate",
                   command=self.calc_unlock).pack(side="left")

        out = ttk.Frame(uk)
        out.pack(side="top", fill="x", pady=(6, 0))
        self.unlock_out = tk.StringVar(value="")
        ent = ttk.Entry(out, textvariable=self.unlock_out, state="readonly",
                        font=(self.mono[0], self.mono[1], "bold"))
        ent.pack(side="left", fill="x", expand=True)
        ttk.Button(out, text="Copy", width=6,
                   command=self._copy_unlock).pack(side="left", padx=(6, 0))

        hint = ttk.Label(
            uk, anchor="w", justify="left", foreground="#555",
            text="Read the RTC date from the console with build_info (prints "
                 "RTC MM/DD/YYYY); the code only uses the date, so it is stable "
                 "for the whole day. Type the result as  unlock <code>  in the "
                 "console. Calculate works offline; Read from panel needs a "
                 "connection. This is a calculator - it never sends the code.")
        hint.pack(side="top", fill="x", pady=(6, 0))
        _autowrap(hint)

    def _build_log(self) -> None:
        lf = ttk.LabelFrame(self.frame, text="Session log", padding=(6, 4))
        lf.pack(side="top", fill="both", expand=False)
        self.log_text = tk.Text(lf, height=9, wrap="none", font=self.mono,
                                state="disabled")
        lsb = ttk.Scrollbar(lf, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=lsb.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        lsb.pack(side="right", fill="y")

    # -------------------------------------------------------------- plumbing
    def _log(self, msg: str) -> None:
        """Thread-safe: queue it, the UI thread writes it."""
        self._events.put(("log", msg))

    def _ui(self, fn, *args) -> None:
        self._events.put(("call", (fn, args)))

    def _drain_events(self) -> None:
        try:
            while True:
                kind, data = self._events.get_nowait()
                if kind == "log":
                    self._write_log(data)
                elif kind == "call":
                    fn, args = data
                    try:
                        fn(*args)
                    except Exception as exc:                # never kill the pump
                        self._write_log(f"! UI update failed: {exc}")
        except queue.Empty:
            pass
        finally:
            self.root.after(80, self._drain_events)

    def _write_log(self, msg: str) -> None:
        self.log_text.configure(state="normal")
        self.log_text.insert("end", f"{time.strftime('%H:%M:%S')}  {msg}\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _set_progress(self, frac: float, text: str = None) -> None:
        self.progress["value"] = max(0, min(1000, int(frac * 1000)))
        if text is not None:
            self.conn_label.configure(text=text)

    def _set_connected(self, on: bool) -> None:
        self.connect_btn.configure(text="Disconnect" if on else "Connect")
        state = "normal" if on else "disabled"
        for w in (self.read_all_btn, self.inst_btn, self.cust_btn, self.user_btn,
                  self.sbaud_btn, self.mem_btn, self.test_btn,
                  self.unlock_read_btn, self.bk_cfg_btn, self.bk_img_btn,
                  self.bk_all_btn, self.bk_pd_btn, self.rs_cfg_btn,
                  self.rs_pd_btn, self.reflash_btn, self.reboot_btn):
            w.configure(state=state)

    def _busy_set(self, on: bool) -> None:
        self._busy = on
        self.cancel_btn.configure(state="normal" if on else "disabled")
        if not on:
            self._set_progress(0.0)

    def _run(self, name: str, fn, then=None) -> None:
        """Run `fn(link)` on a worker thread, guarding against overlap.

        If `fn` returns True, `then` runs on the UI thread once the tab is no
        longer busy, so it can start another panel operation.
        """
        if self._busy:
            messagebox.showinfo("Busy", "Another panel operation is still running.")
            return
        if self.link is None:
            messagebox.showwarning("Not connected", "Connect to the panel first.")
            return
        self._cancel.clear()
        self._busy_set(True)
        self._log(f"--- {name} ---")

        def worker():
            follow_up = None
            try:
                if fn(self.link) is True:
                    follow_up = then
            except pl.PanelError as exc:
                self._log(f"! {exc}")
                self._ui(messagebox.showerror, name, str(exc))
            except Exception as exc:
                self._log(f"! unexpected {type(exc).__name__}: {exc}")
                self._ui(messagebox.showerror, name,
                         f"{type(exc).__name__}: {exc}")
            finally:
                self._ui(self._busy_set, False)
                if follow_up is not None:
                    self._ui(follow_up)

        threading.Thread(target=worker, daemon=True, name="panellink").start()

    def _check_cancel(self) -> None:
        if self._cancel.is_set():
            raise pl.PanelError("stopped at your request")

    # ------------------------------------------------------------ connection
    def refresh_ports(self) -> None:
        ports = pl.list_ports()
        labels = [f"{dev}  -  {desc}" for dev, desc in ports]
        self.port_box["values"] = labels
        self._ports = {f"{dev}  -  {desc}": dev for dev, desc in ports}
        if labels and not self.port_var.get():
            self.port_var.set(labels[0])
        elif not labels:
            self.port_var.set("")

    def toggle_connect(self) -> None:
        if self.link is not None:
            self.disconnect()
        else:
            self.connect()

    def connect(self) -> None:
        label = self.port_var.get()
        device = getattr(self, "_ports", {}).get(label) or label.split(" ")[0]
        if not device:
            messagebox.showwarning("No port", "Pick a serial port first.")
            return
        try:
            baud = int(self.baud_var.get())
        except ValueError:
            baud = 115200
        try:
            self.port = pl.SerialPort(device, baud, timeout=0.05)
        except pl.PanelError as exc:
            messagebox.showerror("Cannot open port", str(exc))
            return
        self.link = pl.PanelLink(self.port, log=self._log)
        self._log(f"opened {device} at {baud} 8N1 ({self.port.backend} backend)")
        self._set_connected(True)
        self._busy_set(True)
        self.connect_btn.configure(state="disabled")

        def worker():
            try:
                self._log("knocking (CONNECT 0x01) - power-cycle the panel now")

                def prog(attempts, left):
                    self._ui(self._set_progress, min(0.95, attempts / 2000.0),
                             f"Knocking... {attempts} sent, {left:.0f}s left. "
                             f"Power-cycle the panel now.")

                ok = self.link.connect(timeout=60.0, progress=prog)
                if not ok:
                    self._log("! panel never answered - it was probably already "
                              "past its boot window")
                    self._ui(self._after_failed_connect)
                    return
                info = self.link.get_target_info()
                self._log(f"connected: {info.get('target_name', '?')} "
                          f"bootloader v{info.get('bootloader_version', '?')}")
                self._ui(self._show_info, info)
                self._ui(self._set_progress, 0.0,
                         f"Connected to {info.get('target_name', 'panel')} "
                         f"on {device} at {baud} baud.")
            except Exception as exc:
                self._log(f"! {exc}")
                self._ui(self._after_failed_connect)
            finally:
                self._ui(self._busy_set, False)
                self._ui(lambda: self.connect_btn.configure(state="normal"))

        threading.Thread(target=worker, daemon=True, name="panel-connect").start()

    def _after_failed_connect(self) -> None:
        self.disconnect(quiet=True)
        self._set_progress(0.0,
                           "Panel did not answer. Press Connect, THEN power-cycle "
                           "it - the bootloader listens for only a few seconds.")

    def disconnect(self, quiet: bool = False) -> None:
        if self.port is not None:
            try:
                self.port.close()
            except Exception:
                pass
        self.port = None
        self.link = None
        self._set_connected(False)
        if not quiet:
            self._log("disconnected")
            self._set_progress(0.0, "Not connected.")

    # ----------------------------------------------------------------- reads
    def _show_info(self, info: dict) -> None:
        lines = [
            f"Target              {info.get('target_name', '?')} "
            f"({info.get('target', '?')})",
            f"Bootloader version  {info.get('bootloader_version', '?')}",
            f"Image size          0x{info.get('image_size', 0):06X}",
            f"Resource table      0x{info.get('restable_addr', 0):06X}",
        ]
        if "config_ptr_b" in info:
            ptr = info["config_ptr_b"]
            agree = " (matches the panel-data address)" \
                if ptr == pl.ADDR_PANEL_DATA else ""
            lines.append(f"Config pointers     0x{info.get('config_ptr_a', 0):06X}, "
                         f"0x{ptr:06X}{agree}")
        lines.append(f"Raw                 {info.get('raw', '')}")
        self.info_text.configure(state="normal")
        self.info_text.delete("1.0", "end")
        self.info_text.insert("1.0", "\n".join(lines))
        self.info_text.configure(state="disabled")

    def read_everything(self) -> None:
        def job(link: pl.PanelLink):
            self._check_cancel()
            home = link.read_memory(pl.ADDR_HOME_ID, 4)
            self._log(f"Z-Wave home ID / serial: "
                      f"0x{int.from_bytes(home, 'little'):08X}")

            self._check_cancel()
            self._code_len, self._code_len_flag = link.read_code_length()
            if self._code_len:
                self._log(f"code length: {self._code_len} digits")
            else:
                self._log(f"! code length not established (flag "
                          f"0x{self._code_len_flag:02X}): code writes are "
                          f"disabled")
            self._ui(self._show_code_len)
            inst = link.read_memory(pl.ADDR_INSTALLER_CODE,
                                    self._shown_code_len())
            self._inst_blob = inst
            self._log(f"installer code raw {inst.hex(' ').upper()} "
                      f"({pl.digit_format(inst)})")
            self._ui(self._show_installer, inst)

            self._check_cancel()
            panel = link.read_memory(pl.ADDR_PANEL_DATA, pl.LEN_PANEL_DATA)
            self._panel_data = panel
            cust = panel[5]
            self._log(f"customer code {pl.describe_customer(cust)}")
            self._ui(self._show_customer, cust)

            self._check_cancel()
            sbaud = link.read_memory(pl.ADDR_SENSOR_UART_BAUD,
                                     pl.LEN_SENSOR_UART_BAUD)
            _b, _desc = pl.decode_sensor_baud(sbaud)
            self._log(f"sensor UART baud raw {sbaud.hex(' ').upper()} -> {_desc}")
            self._ui(self._show_sensor_baud, sbaud)

            self._check_cancel()
            self._log(f"reading {pl.LEN_USER_INFO} bytes of user records "
                      f"from 0x{pl.ADDR_USER_INFO:06X}...")

            def prog(done, total):
                self._ui(self._set_progress, done / total,
                         f"Reading user codes {done}/{total}")

            users = link.read_memory(pl.ADDR_USER_INFO, pl.LEN_USER_INFO,
                                     progress=prog)
            self._user_blob = users
            _recs = pl.decode_user_records(users, self._shown_code_len())
            self._log(f"user records: {sum(1 for r in _recs if r['used'])} of "
                      f"{len(_recs)} slots in use "
                      f"({', '.join(str(r['slot']) for r in _recs if r['used']) or 'none'})")
            self._ui(self._refill_users)
            self._log("read complete")
            self._ui(self._set_progress, 0.0, "Read complete.")

        self._run("Read panel info and codes", job)

    #: How a stored code's format reads in the UI, and whether it is writable.
    _FMT_NOTE = {
        pl.DIGIT_FMT_ASCII: ("ASCII - the format the firmware expects", ""),
        pl.DIGIT_FMT_RAW: ("RAW DIGIT BYTES - the panel cannot match this code; "
                           "re-enter it to repair", "#b00000"),
        pl.DIGIT_FMT_BLANK: ("erased / not set", "#7a5c00"),
        pl.DIGIT_FMT_UNKNOWN: ("UNRECOGNISED - not a stored code; refusing to "
                               "overwrite it", "#b00000"),
    }

    def _show_code_len(self) -> None:
        if self._code_len:
            text = (f"This panel uses {self._code_len}-digit codes. Type the "
                    f"code as you would enter it on the keypad.")
            colour = "#555555"
        elif self._code_len_flag is None:
            text = "Read the panel to find out whether it uses 4 or 6 digits."
            colour = "#555555"
        else:
            text = "Code length not established - code writes are disabled."
            colour = "#b00000"
        self.code_len_note.configure(text=text, foreground=colour)

    def _show_installer(self, raw: bytes) -> None:
        self.inst_raw.configure(text=f"raw: {raw.hex(' ').upper()}")
        digits = pl.decode_digits(raw)
        fmt = pl.digit_format(raw)
        note, colour = self._FMT_NOTE[fmt]
        self.inst_dec.configure(
            text=f"digits: {digits or '(erased / not set)'}   [{note}]",
            foreground=colour or "")

    def _show_customer(self, code: int) -> None:
        self.cust_cur.configure(text=f"current: {pl.describe_customer(code)}")

    def _show_sensor_baud(self, raw: bytes) -> None:
        # Show the raw bytes next to the decoded reading; the dropdown keeps its
        # own (19200) selection so the intended write is never second-guessed.
        _b, desc = pl.decode_sensor_baud(raw)
        self.sbaud_cur.configure(
            text=f"current: {raw.hex(' ').upper()}  ({desc})")

    def _refill_users(self) -> None:
        self.user_tree.delete(*self.user_tree.get_children())
        if not self._user_blob:
            return
        only_used = self.hide_blank.get()
        recs = pl.decode_user_records(self._user_blob, self._shown_code_len())
        in_use = sum(1 for r in recs if r["used"])
        for r in recs:
            if only_used and not r["used"]:
                continue
            if r["inconsistent"]:
                state = (f"in use, but not {self._shown_code_len()} digits"
                         if r["used"] else "holds a code but is NOT enabled")
                tag = "odd"
            elif r["used"]:
                state, tag = "in use", "used"
            elif r["blank"]:
                state, tag = "free (erased)", "free"
            else:
                state, tag = "free", "free"
            self.user_tree.insert(
                "", "end", iid=str(r["addr"]),
                values=(r["slot"], r["code"] or "-",
                        "yes" if r["used"] else "no",
                        f"0x{r['addr']:06X}",
                        r["raw"].hex(" ").upper(), state),
                tags=(tag,))
        self.user_tree.tag_configure("free", foreground="#808080")
        self.user_tree.tag_configure("odd", foreground="#b00000")
        self.user_count.configure(
            text=f"{in_use} of {len(recs)} slots in use")
        if only_used and in_use == 0:
            self.user_tree.insert("", "end", values=(
                "-", "-", "-", "-", "no slot is marked in use", ""))

    def _on_user_select(self, _event=None) -> None:
        sel = self.user_tree.selection()
        if not sel:
            return
        rec = self._selected_user()
        if rec is None:
            self.user_sel.configure(text="Select a user slot above")
            self.user_var.set("")
            return
        self.user_sel.configure(
            text=f"User {rec['slot']} @ 0x{rec['addr']:06X}"
                 + ("" if rec["used"] else "  (free slot)"))
        # Only prefill from a slot that really holds a code. StringVar.set()
        # bypasses the entry's digits-only validation, which only sees typing,
        # so anything else would put non-digits in the field.
        code = rec["code"] if rec["code_fmt"] == pl.DIGIT_FMT_ASCII else ""
        self.user_var.set(code if code.isascii() and code.isdigit() else "")
        self.user_enabled.set(True if not rec["used"] else rec["used"])

    def _selected_user(self):
        """The decoded record for the selected row, or None."""
        sel = self.user_tree.selection()
        if not sel or not self._user_blob:
            return None
        try:
            addr = int(sel[0])
        except ValueError:
            return None
        for rec in pl.decode_user_records(self._user_blob,
                                          self._shown_code_len()):
            if rec["addr"] == addr:
                return rec
        return None

    # ---------------------------------------------------------------- writes
    def _confirm_write(self, what: str, detail: str) -> str:
        """Confirm, then pick where the mandatory sector backup goes."""
        if not messagebox.askyesno(
                f"Change {what}?",
                f"{detail}\n\n"
                f"This erases and rewrites the whole 4 KiB config sector at "
                f"0x{pl.CONFIG_SECTOR:06X}, which also holds the installer code, "
                f"the user codes and the panel-data block. They are read first "
                f"and written back unchanged.\n\n"
                f"The sector is saved to a file before the erase. Continue?"):
            return ""
        path = filedialog.asksaveasfilename(
            title="Save the config-sector backup before writing",
            defaultextension=".bin",
            initialfile=f"config_sector_{time.strftime('%Y%m%d_%H%M%S')}.bin",
            filetypes=[("Binary", "*.bin"), ("All files", "*.*")])
        if not path:
            self._log("cancelled: no backup location chosen")
        return path

    def _apply_edits(self, what: str, edits: dict, backup: str,
                     code_len: int | None = None) -> None:
        """Write `edits`. `code_len` is the length any code in them assumes."""
        def job(link: pl.PanelLink) -> bool:
            # The panel may have been swapped, reflashed or switched between 4
            # and 6 digits since it was read, so check again before the erase.
            if code_len is not None:
                now, flag = link.read_code_length()
                if now != code_len:
                    raise pl.PanelError(
                        f"the panel is no longer using {code_len}-digit codes "
                        f"(length flag 0x{flag:02X}). Nothing was written - "
                        f"read the panel again first.")

            def prog(msg, frac):
                self._ui(self._set_progress, frac, f"{what}: {msg}")
                self._log(f"  {msg}")

            result = link.write_config(edits, backup_path=backup, progress=prog)
            if not result["changed"]:
                self._log("value already matched - nothing written")
                self._ui(messagebox.showinfo, what,
                         "The panel already holds that value. Nothing was written.")
                return False
            before, after = result.get("crc_before"), result.get("crc_after")
            if before is not None and after is not None and before != after:
                crc_note = (f"config_info CRC 0x{before:04X} -> 0x{after:04X}, "
                            f"recomputed and written.\n\n")
                self._log(f"  config_info CRC 0x{before:04X} -> 0x{after:04X}")
            elif before is not None:
                crc_note = f"config_info CRC 0x{before:04X} unchanged.\n\n"
            else:
                crc_note = ""
            self._log(f"{what}: written and verified")
            self._ui(self._set_progress, 0.0, f"{what}: written and verified.")
            self._ui(messagebox.showinfo, what,
                     f"{what} written and verified against a read-back.\n\n"
                     f"{crc_note}"
                     f"Backup of the previous sector:\n{backup}")
            return True

        self._run(what, job, then=self.read_everything)

    def _refuse_code_length(self, what: str) -> bool:
        """True unless the panel is known to use 4- or 6-digit codes."""
        if self._code_len:
            return False
        if self._code_len_flag is None:
            messagebox.showwarning(what, "Read the panel first, so the code "
                                         "length in use can be checked.")
        elif self._code_len_flag == 1:
            messagebox.showerror(
                what,
                f"The panel's settings ask for 6-digit codes, but its firmware "
                f"is not a version known to support them (GC2E 1.24). This can "
                f"happen after going back to factory GC2 firmware.\n\n"
                f"A code of the wrong length could lock you out, so nothing "
                f"was written.")
        else:
            messagebox.showerror(
                what,
                f"The code-length byte at 0x{pl.ADDR_CODE_LEN_FLAG:06X} is "
                f"0x{self._code_len_flag:02X}, which is neither 4-digit (00) "
                f"nor 6-digit (01) mode. Nothing was written.")
        return True

    def _refuse_unrecognised(self, what: str, current: bytes) -> bool:
        """True if `current` is not something we are willing to overwrite.

        An unrecognised field is not a code in any format this tool knows, so
        the safe assumption is that the address is wrong or the read was bad --
        not that it is fine to erase. The config sector holds the rest of the
        panel's programming, so a mistaken write here is expensive.
        """
        if pl.digit_format(current) != pl.DIGIT_FMT_UNKNOWN:
            return False
        messagebox.showerror(
            what,
            f"The bytes currently stored are {current.hex(' ').upper()}, which "
            f"is neither ASCII digits nor an erased field.\n\n"
            f"Refusing to overwrite a field that is not recognised - read the "
            f"panel again, and check the address if it stays like this.")
        self._log(f"refused to write {what}: current bytes "
                  f"{current.hex(' ').upper()} are unrecognised")
        return True

    def change_installer(self) -> None:
        if self._refuse_code_length("Installer code"):
            return
        text = self.inst_var.get().strip()
        try:
            blob = pl.encode_digits(text, self._code_len)
        except ValueError as exc:
            messagebox.showwarning("Installer code", str(exc))
            return
        if self._inst_blob and self._refuse_unrecognised("Installer code",
                                                         self._inst_blob):
            return
        was = pl.digit_format(self._inst_blob) if self._inst_blob else None
        repair = ("\n\nThe code currently stored is in the old raw-digit form, "
                  "which the panel cannot match. Writing it as ASCII repairs "
                  "that." if was == pl.DIGIT_FMT_RAW else "")
        backup = self._confirm_write(
            "the installer code",
            f"Set the installer code to {text} "
            f"(bytes {blob.hex(' ').upper()}, ASCII) at "
            f"0x{pl.ADDR_INSTALLER_CODE:06X}.\n\n"
            f"The config_info CRC at 0x{pl.ADDR_CONFIG_CRC:06X} is recomputed "
            f"and written in the same pass; without it the panel would default "
            f"its whole configuration on the next boot." + repair)
        if backup:
            self._apply_edits("Change installer code",
                              {pl.ADDR_INSTALLER_CODE: blob}, backup,
                              code_len=len(blob))

    def change_customer(self) -> None:
        choice = self.cust_var.get()
        if not choice:
            messagebox.showwarning("Customer code", "Pick a customer code first.")
            return
        value = int(choice.split()[0], 16)
        backup = self._confirm_write(
            "the customer code",
            f"Set the customer / dealer code at 0x{pl.ADDR_CUSTOMER_CODE:06X} "
            f"to {choice}.\n\n"
            f"This is the panel's branding byte; it changes which dealer identity "
            f"the firmware presents.")
        if backup:
            self._apply_edits("Change customer code",
                              {pl.ADDR_CUSTOMER_CODE: bytes([value])}, backup)

    def change_sensor_baud(self) -> None:
        choice = self.sbaud_var.get().strip()
        try:
            baud = int(choice.split()[0])          # "19200 baud" -> 19200
            blob = pl.encode_sensor_baud(baud)     # rejects anything off-whitelist
        except (ValueError, IndexError) as exc:
            messagebox.showwarning("Sensor UART baud", str(exc) or "Pick a baud.")
            return
        backup = self._confirm_write(
            "the sensor UART baud",
            f"Set the sensor-UART default/fallback baud at "
            f"0x{pl.ADDR_SENSOR_UART_BAUD:06X} to {baud} "
            f"(bytes {blob.hex(' ').upper()}, u32 LE).\n\n"
            f"Only these 4 bytes change; the firmware validates the word against "
            f"a fixed whitelist and falls back to 115200 if it is invalid.")
        if backup:
            self._apply_edits("Change sensor UART baud",
                              {pl.ADDR_SENSOR_UART_BAUD: blob}, backup)

    def change_user(self) -> None:
        if self._refuse_code_length("User code"):
            return
        rec = self._selected_user()
        if rec is None:
            messagebox.showwarning("User code",
                                   "Select a user slot in the table first.")
            return
        code_len = self._code_len
        text = self.user_var.get().strip()
        enabled = bool(self.user_enabled.get())
        try:
            blob = pl.encode_user_record(rec["raw"], text, enabled, code_len)
        except ValueError as exc:
            messagebox.showwarning("User code", str(exc))
            return
        if rec["code_fmt"] == pl.DIGIT_FMT_UNKNOWN and rec["used"] \
                and self._refuse_unrecognised("User code", rec["code_raw"]):
            return
        what = "add a user" if not rec["used"] else "change a user code"
        attrs = rec["attrs"].hex(" ").upper()
        backup = self._confirm_write(
            what,
            f"User {rec['slot']} at 0x{rec['addr']:06X}:\n\n"
            f"  code    {text}  (ASCII "
            f"{blob[pl.USER_CODE_OFF:pl.USER_CODE_OFF + code_len].hex(' ').upper()})"
            f" at +0x{pl.USER_CODE_OFF:02X}\n"
            f"  enabled {'yes' if enabled else 'no'}  "
            f"(flag 0x{blob[pl.USER_FLAG_OFF]:02X} at +0x00)\n"
            f"  other   {attrs} after the code, carried across unchanged\n\n"
            f"The whole {pl.USER_REC_SIZE}-byte record is written, and the "
            f"config_info CRC at 0x{pl.ADDR_CONFIG_CRC:06X} is recomputed in "
            f"the same pass.\n\n"
            + (f"WARNING: slot {pl.USER_SLOT_SPECIAL} is probably the duress "
               f"user. Entering its code may send a silent alarm."
               if rec["slot"] == pl.USER_SLOT_SPECIAL else ""))
        if backup:
            self._apply_edits(f"Write user {rec['slot']}",
                              {rec["addr"]: blob}, backup, code_len=code_len)

    def disable_user(self) -> None:
        """Clear a slot's in-use flag, leaving the rest of the record alone."""
        rec = self._selected_user()
        if rec is None:
            messagebox.showwarning("User code",
                                   "Select a user slot in the table first.")
            return
        if not rec["used"]:
            messagebox.showinfo("User code",
                                f"User {rec['slot']} is already not in use.")
            return
        blob = bytearray(rec["raw"])
        blob[pl.USER_FLAG_OFF] = 0x00
        backup = self._confirm_write(
            "disable a user",
            f"Clear the in-use flag for user {rec['slot']} at "
            f"0x{rec['addr']:06X} (+0x00 -> 0x00).\n\n"
            f"The firmware reports a slot with a zero flag as NOT USED. The "
            f"code bytes are left in place, so re-enabling restores it.\n\n"
            f"The config_info CRC is recomputed in the same pass.")
        if backup:
            self._apply_edits(f"Disable user {rec['slot']}",
                              {rec["addr"]: bytes(blob)}, backup)

    # --------------------------------------------------------------- backups
    def backup(self, start: int, end: int, tag: str) -> None:
        size = end - start
        baud = int(self.baud_var.get() or 115200)
        mins = size * 10.0 / baud / 60.0
        if mins > 5 and not messagebox.askyesno(
                "Long read",
                f"Reading 0x{start:06X}-0x{end:06X} ({size / 1024:.0f} KiB) at "
                f"{baud} baud takes roughly {mins:.0f} minutes.\n\n"
                f"The file is written as it goes, and Stop leaves what was read. "
                f"Continue?"):
            return
        path = filedialog.asksaveasfilename(
            title=f"Save {tag}", defaultextension=".bin",
            initialfile=f"GC2_{tag}_{time.strftime('%Y%m%d_%H%M%S')}.bin",
            filetypes=[("Binary", "*.bin"), ("All files", "*.*")])
        if not path:
            return

        def job(link: pl.PanelLink):
            self._log(f"reading 0x{start:06X}-0x{end:06X} -> {path}")
            state = {"last": 0.0}

            def prog(done, total, elapsed):
                self._check_cancel()
                now = time.time()
                if now - state["last"] < 0.4 and done < total:
                    return
                state["last"] = now
                rate = done / max(0.001, elapsed)
                left = (total - done) / max(1.0, rate)
                self._ui(self._set_progress, done / total,
                         f"Backup {done // 1024}/{total // 1024} KiB  "
                         f"({rate / 1024:.1f} KiB/s, ~{left / 60:.0f} min left)")

            res = link.backup_flash(path, start, end, progress=prog)
            self._log(f"wrote {res['bytes']} bytes in {res['seconds']:.0f}s")
            self._ui(self._set_progress, 0.0, f"Backup complete: {path}")
            self._ui(messagebox.showinfo, "Backup complete",
                     f"{res['bytes']} bytes written to\n{path}")

        self._run(f"Backup {tag}", job)

    # -------------------------------------------------- panel-data restore
    def restore_region(self, key) -> None:
        """Write a saved panel-data region back to the panel from a .bin.

        The counterpart of the "Back up ..." button for the same region: a file
        that button produced (raw region bytes, no header) goes back byte for
        byte. This never reflashes firmware - `pl.check_region_bounds()` and
        `pl.region_erase_span()` refuse anything that is not wholly inside
        0x7B8000-0x800000, so no firmware sector can be reached. It is a
        separate path from the reflash guard, which is untouched.
        """
        region = pl.get_restore_region(key)
        path = filedialog.askopenfilename(
            title=f"Saved .bin to restore into {region.label}",
            filetypes=[("Region backup", "*.bin"), ("All files", "*.*")])
        if not path:
            return
        try:
            with open(path, "rb") as fh:
                blob = fh.read()
        except OSError as exc:
            messagebox.showerror("Cannot read file", str(exc))
            return

        # Helpful, not clever: if the file is exactly some OTHER region's size,
        # offer that region rather than failing on a size mismatch. The
        # operator still decides, and the validation below is unchanged.
        if len(blob) != region.length:
            for other in pl.RESTORE_REGIONS:
                if other.key != region.key and len(blob) == other.length:
                    if messagebox.askyesno(
                            "Different region?",
                            f"{os.path.basename(path)} is {len(blob)} bytes, "
                            f"which is exactly the size of:\n\n"
                            f"  {other.describe()}\n\n"
                            f"You picked {region.label} "
                            f"({region.length} bytes).\n\n"
                            f"Restore {other.label} instead?"):
                        region = other
                    break

        try:
            plan = pl.region_payload(region, blob, os.path.basename(path))
        except pl.PanelError as exc:
            messagebox.showerror("Cannot use this file", str(exc))
            self._log(f"restore refused: {exc}")
            return

        data = plan["data"]
        span_start, span_end = pl.region_erase_span(region)
        span = span_end - span_start
        try:
            baud = int(self.baud_var.get() or 115200)
        except ValueError:
            baud = 115200
        # backup read + programming write + verify read, all over the same link
        mins = span * 3 * 10.0 / baud / 60.0
        source = (f"sliced out of a {plan['file_bytes']}-byte dump at "
                  f"offset 0x{plan['offset']:06X}" if plan["sliced"]
                  else f"the whole {plan['file_bytes']}-byte file, used as-is")

        if data.count(0xFF) == len(data) and not messagebox.askyesno(
                "The file's region is empty",
                f"{os.path.basename(path)} carries nothing but 0xFF for "
                f"0x{region.start:06X}-0x{region.end:06X}.\n\n"
                f"Restoring it ERASES this part of the panel's configuration "
                f"and puts nothing back. That is almost always an accident.\n\n"
                f"Write the empty region anyway?"):
            self._log("restore cancelled: source region is blank (0xFF)")
            return

        if not messagebox.askyesno(
                "Restore panel data?",
                f"Source file:\n  {path}\n  {source}\n\n"
                f"Target region:\n  {region.describe()}\n\n"
                f"Writing {len(data)} bytes to 0x{region.start:06X}-"
                f"0x{region.end:06X}.\n"
                f"Sectors erased: 0x{span_start:06X}-0x{span_end:06X} "
                f"({span // pl.SECTOR_SIZE} x 4 KiB)"
                + ("" if region.aligned else
                   "\n  (the region does not fill its sectors - the bytes "
                   "either side are read first and written back unchanged)")
                + f"\n\nThis OVERWRITES the panel's configuration and user "
                  f"data in that range: touchscreen calibration, zones, users, "
                  f"Z-Wave pairings and panel configuration, depending on how "
                  f"much of the region you are restoring.\n\n"
                  f"Nothing below 0x{pl.PANEL_DATA_START:06X} is touched - this "
                  f"is not a firmware reflash.\n\n"
                  f"At {baud} baud allow roughly {mins:.0f} minute(s) "
                  f"(backup read + write + verify read).\n\n"
                  f"The current contents are saved to a file you choose next, "
                  f"before anything is erased. Continue?"):
            self._log("restore cancelled at the summary")
            return

        typed = _ask_text(self.root, "Confirm restore",
                          "Type RESTORE to confirm you want to overwrite the "
                          "panel's configuration / user data in this region:")
        if (typed or "").strip().upper() != "RESTORE":
            self._log("restore cancelled at confirmation")
            return

        backup = filedialog.asksaveasfilename(
            title="Save the panel's CURRENT contents before restoring",
            defaultextension=".bin",
            initialfile=f"GC2_{region.key}_before_restore_"
                        f"{time.strftime('%Y%m%d_%H%M%S')}.bin",
            filetypes=[("Binary", "*.bin"), ("All files", "*.*")])
        if not backup:
            self._log("restore cancelled: no pre-restore backup location chosen")
            messagebox.showinfo(
                "Restore cancelled",
                "Nothing was written. A pre-restore backup of the panel's "
                "current contents is mandatory.")
            return

        def job(link: pl.PanelLink):
            state = {"last": 0.0}

            def prog(msg, frac):
                self._check_cancel()
                now = time.time()
                if now - state["last"] > 0.4 or frac >= 1.0:
                    state["last"] = now
                    self._ui(self._set_progress, frac, f"Restore: {msg}")
                    self._log(f"  {msg}")

            self._log(f"restoring {region.key} 0x{region.start:06X}-"
                      f"0x{region.end:06X} from {path} ({source})")
            res = link.write_region(region, data, backup_path=backup,
                                    progress=prog)
            if not res["changed"]:
                self._log("panel already held these bytes - nothing written")
                self._ui(self._set_progress, 0.0,
                         "Restore: the panel already matched the file.")
                self._ui(messagebox.showinfo, "Nothing to write",
                         f"The panel already holds exactly these bytes in "
                         f"{region.label}. Nothing was erased or written.\n\n"
                         f"Its contents were still saved to:\n{backup}")
                return
            self._log(f"restored {res['sectors_written']} sector(s) "
                      f"({res['bytes'] / 1024:.0f} KiB), skipped "
                      f"{res['sectors_skipped']} already-matching, verified by "
                      f"read-back in {res['seconds'] / 60:.1f} min")
            self._ui(self._set_progress, 0.0,
                     "Restore complete and verified. Reboot the panel.")
            self._ui(messagebox.showinfo, "Restore complete",
                     f"{region.label}\n0x{region.start:06X}-0x{region.end:06X} "
                     f"restored from\n{os.path.basename(path)}\n\n"
                     f"{res['sectors_written']} sector(s) written, "
                     f"{res['sectors_skipped']} already matched, and the whole "
                     f"range was verified against a read-back.\n\n"
                     f"The panel's previous contents are saved at:\n{backup}\n\n"
                     f"The panel must RESTART to pick up restored "
                     f"configuration - press 'Reboot panel (exit bootloader)' "
                     f"now, or power-cycle it.")

        self._run(f"Restore {region.key}", job)

    @staticmethod
    def _parse_num(text: str, hex_default: bool) -> int:
        """Accept 0x7F0034, 7F0034, or 64. Bare digits are decimal for a
        length and hex for an address, which is what people actually type."""
        s = text.strip().replace(" ", "")
        if not s:
            raise ValueError("empty")
        if s.lower().startswith("0x"):
            return int(s, 16)
        if hex_default:
            return int(s, 16)
        return int(s, 10)

    def read_address(self) -> None:
        """Read an arbitrary range and hexdump it into the session log."""
        try:
            addr = self._parse_num(self.mem_addr.get(), hex_default=True)
            n = self._parse_num(self.mem_len.get(), hex_default=False)
        except ValueError:
            messagebox.showwarning(
                "Read memory",
                "Address and length must be numbers, e.g. 0x7F0034 and 64.")
            return
        if not (0 <= addr < pl.FLASH_SIZE):
            messagebox.showwarning(
                "Read memory",
                f"Address must be within 0..0x{pl.FLASH_SIZE - 1:06X}.")
            return
        if not (0 < n <= 0x10000) or addr + n > pl.FLASH_SIZE:
            messagebox.showwarning(
                "Read memory",
                f"Length must be 1..65536 and must not run past "
                f"0x{pl.FLASH_SIZE:06X}.")
            return

        def job(link: pl.PanelLink):
            def prog(done, total):
                self._ui(self._set_progress, done / total,
                         f"Reading {done}/{total} bytes")

            data = link.read_memory(addr, n,
                                    progress=prog if n > pl.MAX_READ else None)
            self._log(f"read 0x{addr:06X} +{n}:")
            for line in pl.hexdump(data, base=addr).splitlines():
                self._log("  " + line)
            if n in (2, 4):
                self._log(f"  as u{n * 8} LE 0x{int.from_bytes(data, 'little'):0{n * 2}X}"
                          f"   BE 0x{int.from_bytes(data, 'big'):0{n * 2}X}")
            self._ui(self._set_progress, 0.0,
                     f"Read {n} bytes from 0x{addr:06X}.")

        self._run(f"Read 0x{addr:06X}", job)

    # ---------------------------------------------------------- debug unlock
    def calc_unlock(self) -> None:
        """Compute the unlock code. Offline -- never touches the panel."""
        try:
            sn = self._parse_num(self.unlock_sn.get(), hex_default=True)
            mm = int(self.unlock_mm.get())
            dd = int(self.unlock_dd.get())
            yy = int(self.unlock_yy.get())
        except ValueError:
            messagebox.showwarning(
                "Unlock code",
                "Serial must be hex (e.g. 0x01299905) and the date three "
                "numbers, e.g. M=1 D=1 Y=2005.")
            return
        if not (1 <= mm <= 12 and 1 <= dd <= 31):
            messagebox.showwarning("Unlock code",
                                   "Month must be 1-12 and day 1-31.")
            return
        code = pl.unlock_code(sn, dd, mm, yy)
        self.unlock_out.set(f"unlock {code:08x}")
        self._log(f"unlock code  serial 0x{sn & 0xFFFFFFFF:08X}  "
                  f"{mm:02d}/{dd:02d}/{yy:04d}  ->  unlock {code:08x}")
        # The RTC may have rolled a day; show the neighbours so a near-miss is
        # obvious without a second round-trip.
        for delta, label in ((-1, "prev day"), (1, "next day")):
            d2 = dd + delta
            if 1 <= d2 <= 31:
                self._log(f"    {label} {mm:02d}/{d2:02d}/{yy:04d}: "
                          f"unlock {pl.unlock_code(sn, d2, mm, yy):08x}")

    def _copy_unlock(self) -> None:
        text = self.unlock_out.get()
        if not text:
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self._log(f"copied to clipboard: {text}")

    def read_unlock_serial(self) -> None:
        """Fill the serial field from the panel's calibration_info."""
        def job(link: pl.PanelLink):
            data = link.read_memory(pl.UNLOCK_SERIAL_ADDR, 4)
            sn = int.from_bytes(data, "little")
            self._log(f"serial at 0x{pl.UNLOCK_SERIAL_ADDR:06X} = 0x{sn:08X} "
                      f"({data.hex(' ').upper()})")
            self._ui(self.unlock_sn.set, f"0x{sn:08X}")
            if sn in (0, 0xFFFFFFFF):
                self._log("  warning: serial reads blank - calibration_info may "
                          "be missing; the unlock code will be wrong")

        self._run("Read serial", job)

    def test_link(self) -> None:
        """Non-destructive: what can this link actually do?"""
        def job(link: pl.PanelLink):
            self._ui(self._set_progress, 0.3, "Testing the link...")
            report = link.diagnose(log=self._log)
            self._ui(self._set_progress, 0.0, "Link test complete.")
            block = report.get("write_block")
            if isinstance(block, int):
                summary = (f"Reads work. Largest accepted write: {block} bytes"
                           + ("." if block == pl.WRITE_BLOCK else
                              f"\n\nReflash will use {block}-byte blocks."))
            else:
                summary = ("Writes are not being answered at any size.\n\n"
                           "See the session log for which step failed.")
            self._ui(messagebox.showinfo, "Link test", summary)

        self._run("Test link", job)

    def _config_toggled(self) -> None:
        """Make the armed state obvious: this checkbox can erase a panel."""
        on = bool(self.write_config.get())
        self.cfg_warn.configure(foreground="#b00000" if on else "#7a5c00")
        self.reflash_btn.configure(
            text="Reflash panel + CONFIG DATA from .bin..." if on
            else "Reflash panel from .bin...")
        self._log("write configuration data: "
                  + ("ON - panel data WILL be overwritten"
                     if on else "off - panel data preserved"))

    def _chosen_block(self) -> int:
        choice = self.block_var.get()
        return 0 if choice == "auto" else int(choice)

    # --------------------------------------------------------------- reflash
    def reflash(self) -> None:
        path = filedialog.askopenfilename(
            title="Firmware image to program",
            filetypes=[("Firmware image", "*.bin"), ("All files", "*.*")])
        if not path:
            return
        try:
            image = open(path, "rb").read()
        except OSError as exc:
            messagebox.showerror("Cannot read image", str(exc))
            return

        size = len(image)
        cfg = bool(self.write_config.get())

        if size not in (pl.IMAGE_SIZE, pl.FLASH_SIZE):
            messagebox.showerror(
                "Wrong size",
                f"{os.path.basename(path)} is {size} bytes.\n\n"
                f"Expected {pl.IMAGE_SIZE} (0x{pl.IMAGE_SIZE:X}) for a firmware "
                f"container, or {pl.FLASH_SIZE} (0x{pl.FLASH_SIZE:X}) for a "
                f"whole-device image.")
            return

        if cfg and size != pl.FLASH_SIZE:
            # Never pad. 0xFF over the panel-data region is what wipes a panel.
            messagebox.showerror(
                "Needs a whole-device image",
                f"'Write configuration data' is on, but "
                f"{os.path.basename(path)} is only {size} bytes.\n\n"
                f"That file ends at 0x{pl.IMAGE_SIZE:06X} and carries no panel "
                f"data. Padding it out to {pl.FLASH_SIZE} bytes is exactly what "
                f"erases touchscreen calibration, zones, users and Z-Wave "
                f"pairings, so this is refused rather than padded.\n\n"
                f"Either supply a full {pl.FLASH_SIZE}-byte image, or turn the "
                f"checkbox off to write firmware only.")
            return

        if cfg:
            info = pl.panel_data_summary(image)
            if info.get("blank"):
                if not messagebox.askyesno(
                        "Panel-data region is empty",
                        f"{os.path.basename(path)} is the right size, but its "
                        f"panel-data region (0x{pl.PANEL_DATA_START:06X}-"
                        f"0x{pl.PANEL_DATA_END:06X}) is entirely 0xFF.\n\n"
                        f"Writing it will ERASE the panel's touchscreen "
                        f"calibration, zones, users and Z-Wave pairings and put "
                        f"nothing back. This is almost always an accident.\n\n"
                        f"Write the empty region anyway?"):
                    return
            elif info.get("blank_objects"):
                if not messagebox.askyesno(
                        "Some panel-data objects are empty",
                        "These objects are blank (0xFF) in the image and will be "
                        "erased on the panel:\n\n  "
                        + "\n  ".join(info["blank_objects"])
                        + "\n\nContinue?"):
                    return

        rng = (f"0x000000-0x{pl.PANEL_DATA_END:06X} (firmware AND panel data)"
               if cfg else f"0x000000-0x{pl.IMAGE_SIZE:06X} (firmware only; "
                           f"panel data preserved)")
        if not messagebox.askyesno(
                "Reflash the panel?",
                f"Program {os.path.basename(path)} ({size / 1024 / 1024:.2f} MiB).\n\n"
                f"This ERASES and reprograms {rng}.\n\n"
                + ("Touchscreen calibration, zones, users, Z-Wave pairings and "
                   "panel configuration will be REPLACED by the image.\n\n"
                   if cfg else "")
                + f"At {self.baud_var.get()} baud expect roughly "
                  f"{'12-18' if cfg else '10-15'} minutes, and the panel is "
                  f"unbootable until it finishes.\n\n"
                  f"Do not interrupt it, and have a verified backup and a JTAG "
                  f"recovery path ready.\n\nContinue?"):
            return
        typed = _ask_text(self.root, "Confirm reflash",
                          "Type REFLASH to confirm you want to erase and "
                          "reprogram the panel:")
        if (typed or "").strip().upper() != "REFLASH":
            self._log("reflash cancelled at confirmation")
            return

        forced = self._chosen_block()

        def job(link: pl.PanelLink):
            state = {"last": 0.0}

            def prog(msg, frac):
                self._check_cancel()
                now = time.time()
                # never throttle away a one-off step message
                if now - state["last"] > 0.4 or frac >= 1.0 or "programming" not in msg:
                    state["last"] = now
                    self._ui(self._set_progress, frac, f"Reflash: {msg}")
                    self._log(f"  {msg}")

            res = link.reflash(image, progress=prog, block_size=forced or None,
                               write_config=cfg)
            self._log(f"programmed {res['blocks_written']} blocks "
                      f"({res['bytes'] / 1024:.0f} KiB), skipped "
                      f"{res['blocks_skipped']} blank, in {res['seconds'] / 60:.1f} min")
            self._ui(self._set_progress, 0.0, "Reflash complete - panel reset sent.")
            self._ui(messagebox.showinfo, "Reflash complete",
                     f"Programmed {res['blocks_written']} blocks "
                     f"({res['bytes'] / 1024:.0f} KiB) up to "
                     f"0x{res['end']:06X} and sent a bootloader reset.\n\n"
                     + ("Panel data was rewritten from the image.\n\n"
                        if res.get("wrote_config")
                        else "Panel data above 0x7B8000 was left untouched.\n\n")
                     + "Watch the panel come up before disconnecting.")

        self._run("Reflash", job)

    # ---------------------------------------------------------------- reboot
    def reboot_panel(self) -> None:
        """Reboot the panel out of the bootloader.

        Sends the SAME command the reflash flow issues at completion -
        `PanelLink.reset()` (BOOTLOADER_RESET, 0x0B) - so a config-only edit
        (e.g. the sensor-UART baud) can be applied by cleanly leaving the
        bootloader, without a whole reflash. The panel restarts into firmware
        and leaves the service port, so the tab disconnects afterwards, exactly
        as it would once a reflash's reset has been sent.
        """
        if not messagebox.askyesno(
                "Reboot panel",
                "Reboot the panel out of the bootloader now?\n\n"
                "This sends the same bootloader reset the reflash flow issues at "
                "completion (BOOTLOADER_RESET, 0x0B). The panel restarts into "
                "firmware and leaves the service-port bootloader, so this tab "
                "will disconnect. Reconnect (Connect, then power-cycle) if you "
                "need the bootloader again.\n\nContinue?"):
            return

        def job(link: pl.PanelLink):
            self._ui(self._set_progress, 0.5, "Rebooting the panel...")
            link.reset()
            self._log("bootloader reset sent (BOOTLOADER_RESET 0x0B) - panel "
                      "rebooting into firmware")
            # The panel has left the bootloader; the link can no longer talk to
            # it, so close the port and drop to a disconnected state (quiet, so
            # we can show a reboot-specific status instead of the generic one).
            self._ui(self.disconnect, True)
            self._ui(self._set_progress, 0.0,
                     "Panel rebooted out of the bootloader - tab disconnected.")
            self._ui(messagebox.showinfo, "Reboot panel",
                     "Bootloader reset sent. The panel is rebooting into "
                     "firmware and has left the bootloader, so the tab is now "
                     "disconnected.\n\nReconnect (Connect, then power-cycle) if "
                     "you need the bootloader again.")

        self._run("Reboot panel", job)


def _ask_text(root, title: str, prompt: str) -> str:
    """A tiny modal text prompt (simpledialog pulls in another Tk submodule)."""
    dlg = tk.Toplevel(root)
    dlg.title(title)
    dlg.transient(root)
    dlg.resizable(False, False)
    ttk.Label(dlg, text=prompt, wraplength=380,
              padding=(12, 12, 12, 6)).pack(side="top", fill="x")
    var = tk.StringVar()
    entry = ttk.Entry(dlg, textvariable=var, width=30)
    entry.pack(side="top", padx=12, pady=(0, 8))
    entry.focus_set()
    out = {"value": ""}

    def ok(_e=None):
        out["value"] = var.get()
        dlg.destroy()

    btns = ttk.Frame(dlg, padding=(12, 0, 12, 12))
    btns.pack(side="top", fill="x")
    ttk.Button(btns, text="OK", command=ok).pack(side="right")
    ttk.Button(btns, text="Cancel", command=dlg.destroy).pack(side="right", padx=6)
    entry.bind("<Return>", ok)
    dlg.bind("<Escape>", lambda _e: dlg.destroy())
    dlg.grab_set()
    root.wait_window(dlg)
    return out["value"]


def build(nb: ttk.Notebook, app) -> DiagnosticsTab:
    """Entry point the explorer calls."""
    return DiagnosticsTab(nb, app)
