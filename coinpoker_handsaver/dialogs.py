"""Small tkinter prompts used by the tray menu (stdlib only).

tkinter's simpledialog parented to a withdrawn root shows up on Windows but
never receives keyboard focus when launched from a tray app: the process is
in the background and Windows' foreground lock keeps focus elsewhere. These
prompts use a real, visible root window, keep it topmost, and explicitly
pull it to the foreground.

Each prompt blocks its calling thread; call them from a worker thread, never
from the tray's own thread. Only one prompt is shown at a time.
"""
import os
import threading

_lock = threading.Lock()


def _force_foreground(root):
    root.lift()
    root.attributes("-topmost", True)
    if os.name == "nt":
        try:
            import ctypes
            user32 = ctypes.windll.user32
            hwnd = user32.GetParent(root.winfo_id()) or root.winfo_id()
            # Tapping Alt lifts Windows' foreground lock for a background
            # process, so SetForegroundWindow actually takes effect.
            user32.keybd_event(0x12, 0, 0, 0)
            user32.keybd_event(0x12, 0, 2, 0)
            user32.SetForegroundWindow(hwnd)
        except Exception:
            pass
    root.focus_force()


def _center(root, width, height):
    x = (root.winfo_screenwidth() - width) // 2
    y = (root.winfo_screenheight() - height) // 3
    root.geometry("{}x{}+{}+{}".format(width, height, x, y))


def ask_string(title, prompt, initial="", show=None, validate=None):
    """Return the entered text, or None if cancelled.

    `validate(text)` may return an error message to keep the prompt open.
    """
    import tkinter as tk

    with _lock:
        result = {"value": None}
        root = tk.Tk()
        root.title(title)
        root.resizable(False, False)
        _center(root, 420, 150)

        frame = tk.Frame(root, padx=12, pady=10)
        frame.pack(fill="both", expand=True)
        tk.Label(frame, text=prompt, justify="left", anchor="w").pack(fill="x")
        var = tk.StringVar(value="" if initial is None else str(initial))
        entry = tk.Entry(frame, textvariable=var, show=show or "")
        entry.pack(fill="x", pady=(6, 2))
        error = tk.Label(frame, text="", fg="#b00020", anchor="w")
        error.pack(fill="x")

        def ok(*_a):
            text = var.get()
            msg = validate(text) if validate else None
            if msg:
                error.config(text=msg)
                entry.focus_set()
                return
            result["value"] = text
            root.destroy()

        def cancel(*_a):
            root.destroy()

        buttons = tk.Frame(frame)
        buttons.pack(fill="x", pady=(4, 0))
        tk.Button(buttons, text="Cancel", width=10, command=cancel).pack(side="right")
        tk.Button(buttons, text="OK", width=10, command=ok).pack(side="right", padx=6)
        root.bind("<Return>", ok)
        root.bind("<Escape>", cancel)
        root.protocol("WM_DELETE_WINDOW", cancel)

        def focus():
            _force_foreground(root)
            entry.focus_set()
            entry.select_range(0, "end")
            entry.icursor("end")

        root.after(50, focus)
        root.mainloop()
        return result["value"]


def ask_integer(title, prompt, initial=0, minvalue=None, maxvalue=None):
    def check(text):
        try:
            n = int(text.strip())
        except ValueError:
            return "Enter a whole number."
        if minvalue is not None and n < minvalue:
            return "Must be at least {}.".format(minvalue)
        if maxvalue is not None and n > maxvalue:
            return "Must be at most {}.".format(maxvalue)
        return None

    text = ask_string(title, prompt, initial=initial, validate=check)
    return None if text is None else int(text.strip())


def ask_open_file(title, filetypes):
    """Native file picker; returns a path or None."""
    import tkinter as tk
    from tkinter import filedialog

    with _lock:
        root = tk.Tk()
        root.attributes("-alpha", 0.0)  # invisible owner for the native dialog
        _center(root, 1, 1)
        root.update()
        _force_foreground(root)
        try:
            path = filedialog.askopenfilename(title=title, parent=root,
                                              filetypes=filetypes)
        finally:
            root.destroy()
        return path or None


SETTINGS_FIELDS = (
    # key, kind, label
    ("autostart", "bool", "Start at Windows login"),
    ("alerts_enabled", "bool", "Show notifications when something needs attention"),
    ("alert_no_hands_minutes", "int", "Warn when no hands are saved for (minutes, 0 = never)"),
    ("update_check", "bool", "Check for new versions"),
    ("tables_enabled", "bool", "Manage tables automatically"),
    ("max_tables", "int", "Tables to keep open (0 = all)"),
    ("games", "choice", "Games"),
    ("min_big_blind_plo", "float", "Minimum big blind for PLO tables (0 = any)"),
    ("min_big_blind_nlh", "float", "Minimum big blind for NLH tables (0 = any)"),
    ("auto_open", "bool", "Open tables when the app starts"),
    ("reopen_closed", "bool", "Reopen tables that close"),
    ("close_dead_tables", "bool",
     "Close and replace tables that stop dealing (e.g. 'Table is closed')"),
    ("auto_launch", "bool", "Launch CoinPoker automatically"),
    ("client_path", "path", "CoinPoker executable (blank = auto-detect)"),
    ("drain_enabled", "bool", "Send hands to the log drain"),
    ("drain_endpoint", "str", "Endpoint URL"),
    ("drain_token", "secret", "API token"),
    ("write_per_hand_files", "bool", "Also write one .json file per hand (uses more disk)"),
)
GAME_CHOICES = (("both", "PLO and NLH"), ("plo", "PLO only"), ("nlh", "NLH only"))


def validate_settings(values):
    """Return {key: error} for invalid settings (empty dict = valid)."""
    errors = {}
    for key, lo, hi in (("max_tables", 0, 200), ("alert_no_hands_minutes", 0, 1440)):
        try:
            n = int(str(values.get(key, "")).strip())
            if not lo <= n <= hi:
                raise ValueError
        except ValueError:
            errors[key] = "Enter a number from {} to {}".format(lo, hi)
    for key in ("min_big_blind_plo", "min_big_blind_nlh"):
        try:
            x = float(str(values.get(key, "0")).strip().replace(",", ".") or 0)
            if not 0 <= x <= 100000:
                raise ValueError
        except ValueError:
            errors[key] = "Enter a number such as 0.25 (0 = any)"
    endpoint = str(values.get("drain_endpoint") or "").strip()
    if endpoint and not endpoint.lower().startswith(("http://", "https://")):
        errors["drain_endpoint"] = "Must start with https:// (or http://)"
    if values.get("drain_enabled") and not endpoint:
        errors["drain_endpoint"] = "Required when the log drain is on"
    return errors


def settings_window(values, test_drain=None, version=""):
    """Show the Settings window; return the edited values or None.

    `test_drain(endpoint, token)` -> (ok, detail) runs off the UI thread.
    """
    import tkinter as tk
    from tkinter import ttk

    with _lock:
        result = {"value": None}
        root = tk.Tk()
        root.title("CoinPoker Hand Saver - Settings")
        root.resizable(False, False)
        outer = ttk.Frame(root, padding=12)
        outer.pack(fill="both", expand=True)
        tabs = ttk.Notebook(outer)
        tabs.pack(fill="both", expand=True)

        pages = {}
        for name in ("General", "Tables", "Log drain", "Storage"):
            f = ttk.Frame(tabs, padding=12)
            f.columnconfigure(1, weight=1)
            tabs.add(f, text=name)
            pages[name] = f
        page_of = {
            "autostart": "General", "alerts_enabled": "General",
            "alert_no_hands_minutes": "General", "update_check": "General",
            "tables_enabled": "Tables", "max_tables": "Tables", "games": "Tables",
            "min_big_blind_plo": "Tables", "min_big_blind_nlh": "Tables",
            "auto_open": "Tables", "reopen_closed": "Tables",
            "close_dead_tables": "Tables",
            "auto_launch": "Tables", "client_path": "Tables",
            "drain_enabled": "Log drain", "drain_endpoint": "Log drain",
            "drain_token": "Log drain", "write_per_hand_files": "Storage",
        }
        rows = {name: 0 for name in pages}
        vars_, errors = {}, {}

        for key, kind, label in SETTINGS_FIELDS:
            page = pages[page_of[key]]
            r = rows[page_of[key]]
            if kind == "bool":
                v = tk.BooleanVar(value=bool(values.get(key)))
                ttk.Checkbutton(page, text=label, variable=v).grid(
                    row=r, column=0, columnspan=3, sticky="w", pady=3)
            else:
                ttk.Label(page, text=label).grid(row=r, column=0, sticky="w",
                                                 pady=(6, 0), columnspan=3)
                r += 1
                if kind == "choice":
                    labels = [lbl for _, lbl in GAME_CHOICES]
                    current = dict(GAME_CHOICES).get(values.get(key), labels[0])
                    v = tk.StringVar(value=current)
                    ttk.Combobox(page, textvariable=v, values=labels,
                                 state="readonly", width=20).grid(
                        row=r, column=0, sticky="w")
                else:
                    raw = values.get(key)
                    v = tk.StringVar(value="" if raw is None else str(raw))
                    entry = ttk.Entry(page, textvariable=v, width=48,
                                      show="*" if kind == "secret" else "")
                    entry.grid(row=r, column=0, columnspan=2, sticky="we")
                    if kind == "secret":
                        shown = tk.BooleanVar(value=False)
                        ttk.Checkbutton(
                            page, text="Show", variable=shown,
                            command=lambda e=entry, s=shown: e.config(
                                show="" if s.get() else "*")).grid(
                            row=r, column=2, padx=(6, 0))
                    if kind == "path":
                        def browse(var=v):
                            from tkinter import filedialog
                            p = filedialog.askopenfilename(
                                parent=root, title="Select CoinPoker executable",
                                filetypes=[("CoinPoker", "CoinPoker*.exe"),
                                           ("Executables", "*.exe"),
                                           ("All files", "*.*")])
                            if p:
                                var.set(p)
                        ttk.Button(page, text="Browse...", command=browse).grid(
                            row=r, column=2, padx=(6, 0))
                err = ttk.Label(page, text="", foreground="#b00020")
                r += 1
                err.grid(row=r, column=0, columnspan=3, sticky="w")
                errors[key] = err
            vars_[key] = v
            rows[page_of[key]] = r + 1

        # Log drain: test button
        drain_page = pages["Log drain"]
        r = rows["Log drain"]
        test_result = ttk.Label(drain_page, text="")
        if test_drain:
            pending = {}

            def run_test():
                test_result.config(text="Sending a test hand...", foreground="")
                endpoint = vars_["drain_endpoint"].get().strip()
                token = vars_["drain_token"].get().strip()

                def worker():
                    try:
                        pending["r"] = test_drain(endpoint, token)
                    except Exception as e:
                        pending["r"] = (False, str(e))
                threading.Thread(target=worker, daemon=True).start()

                def poll():
                    if "r" not in pending:
                        root.after(200, poll)
                        return
                    ok, detail = pending.pop("r")
                    test_result.config(
                        text=("Accepted (HTTP {})".format(detail) if ok
                              else "Failed: {}".format(detail)),
                        foreground="#1b7f3b" if ok else "#b00020")
                root.after(200, poll)

            ttk.Button(drain_page, text="Send test hand", command=run_test).grid(
                row=r, column=0, sticky="w", pady=(10, 0))
            test_result.grid(row=r + 1, column=0, columnspan=3, sticky="w")

        storage_note = (
            "Hands are always saved to a daily .ndjson file; older days are "
            "compressed automatically.\nPer-hand files are handy for browsing "
            "but take roughly 40 KB each.")
        ttk.Label(pages["Storage"], text=storage_note, foreground="#555",
                  justify="left").grid(row=rows["Storage"], column=0,
                                       columnspan=3, sticky="w", pady=(10, 0))

        def collect():
            out = {}
            for key, kind, _ in SETTINGS_FIELDS:
                v = vars_[key].get()
                if kind == "choice":
                    v = {lbl: k for k, lbl in GAME_CHOICES}.get(v, "both")
                elif kind in ("str", "secret", "path"):
                    v = v.strip()
                out[key] = v
            return out

        def save(*_a):
            values_out = collect()
            problems = validate_settings(values_out)
            for key, label in errors.items():
                label.config(text=problems.get(key, ""))
            if problems:
                first = next(iter(problems))
                tabs.select(pages[page_of[first]])
                return
            for key in ("max_tables", "alert_no_hands_minutes"):
                values_out[key] = int(str(values_out[key]).strip())
            for key in ("min_big_blind_plo", "min_big_blind_nlh"):
                x = float(str(values_out[key]).strip().replace(",", ".") or 0)
                values_out[key] = int(x) if x == int(x) else x
            result["value"] = values_out
            root.destroy()

        def cancel(*_a):
            root.destroy()

        bar = ttk.Frame(outer)
        bar.pack(fill="x", pady=(10, 0))
        if version:
            ttk.Label(bar, text="v" + version, foreground="#888").pack(side="left")
        ttk.Button(bar, text="Cancel", command=cancel).pack(side="right")
        ttk.Button(bar, text="Save", command=save).pack(side="right", padx=6)
        root.bind("<Escape>", cancel)
        root.protocol("WM_DELETE_WINDOW", cancel)
        root.update_idletasks()
        w, h = root.winfo_reqwidth(), root.winfo_reqheight()
        _center(root, max(w, 520), h)
        root.after(50, lambda: _force_foreground(root))
        root.mainloop()
        return result["value"]
