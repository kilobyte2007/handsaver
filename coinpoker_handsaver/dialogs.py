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
