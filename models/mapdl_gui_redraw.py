"""One-shot Windows GUI redraw; no global keyboard events or foreground changes.

Only a uniquely named MAPDL session and its empty command edit may be targeted.
If the native controls cannot be identified, leave the session untouched and
provide the manual APDL command in the diagnostic file.
"""
from pathlib import Path
import time


def choose_edit(combos, edits):
    """Accept only one candidate, prefer the editable history combo."""
    combos=set(combos); edits=set(edits)
    if combos:
        return next(iter(combos)) if len(combos)==1 else None
    return next(iter(edits)) if len(edits)==1 else None


def wait_and_redraw(root, find_edit, submit, *, timeout=120, settle=2.0,
                    clock=time.monotonic, sleep=time.sleep):
    root = Path(root)
    deadline = clock() + timeout
    stable = None
    since = 0.0
    while clock() < deadline:
        candidate = find_edit() if (root/'bt_loaded.flag').exists() else None
        if candidate is None or candidate != stable:
            stable = candidate
            since = clock()
        elif clock() - since >= settle:
            # Recheck the target before submitting. Never retry a submission:
            # a slow MAPDL could otherwise receive the command twice.
            if find_edit() != candidate:
                stable = None
                continue
            if not submit(candidate, '/INPUT,gui_redraw,inp'):
                return 'Befehlsfeld nicht erreichbar; /INPUT,paper_view,inp manuell ausführen.'
            end = clock() + 30
            while clock() < end:
                if (root/'bt_redrawn.flag').exists():
                    return 'GUI-Neuzeichnung ausgeführt (Darstellung in MAPDL prüfen).'
                sleep(0.25)
            return 'Neuzeichnung gesendet, nicht bestätigt; /INPUT,paper_view,inp manuell ausführen.'
        sleep(0.25)
    return 'GUI/Befehlsfeld nicht eindeutig bereit; /INPUT,paper_view,inp manuell ausführen.'


def redraw_after_startup(process, job, root):
    root = Path(root)
    try:
        find_edit, submit = _windows_commands(job, root)
        status = wait_and_redraw(root, find_edit, submit)
    except Exception as exc:
        status = f'Automatische Neuzeichnung nicht möglich: {exc}; /INPUT,paper_view,inp manuell ausführen.'
    try:
        (root/'bt_view_status.txt').write_text(status+'\n', encoding='utf-8')
    except OSError:
        pass


def _windows_commands(job, root):
    import ctypes as c
    from ctypes import wintypes as w
    user = c.WinDLL('user32', use_last_error=True)
    callback = c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    user.EnumWindows.argtypes = [callback,w.LPARAM]
    user.EnumChildWindows.argtypes = [w.HWND,callback,w.LPARAM]
    user.GetWindowTextW.argtypes = [w.HWND,w.LPWSTR,c.c_int]
    user.GetClassNameW.argtypes = [w.HWND,w.LPWSTR,c.c_int]
    user.GetWindowRect.argtypes = [w.HWND,c.POINTER(w.RECT)]
    user.GetParent.argtypes = [w.HWND]; user.GetParent.restype = w.HWND
    for name in ('IsWindowVisible','IsWindowEnabled','IsWindow'):
        getattr(user,name).argtypes = [w.HWND]
    user.SendMessageTimeoutW.argtypes = [w.HWND,w.UINT,w.WPARAM,w.LPARAM,w.UINT,w.UINT,c.POINTER(c.c_size_t)]
    user.SendMessageTimeoutW.restype = w.LPARAM
    user.PostMessageW.argtypes = [w.HWND,w.UINT,w.WPARAM,w.LPARAM]
    user.PostMessageW.restype = w.BOOL

    class ComboBoxInfo(c.Structure):
        _fields_ = [('cbSize',w.DWORD),('rcItem',w.RECT),('rcButton',w.RECT),
                    ('stateButton',w.DWORD),('hwndCombo',w.HWND),('hwndItem',w.HWND),('hwndList',w.HWND)]
    user.GetComboBoxInfo.argtypes=[w.HWND,c.POINTER(ComboBoxInfo)]
    user.GetComboBoxInfo.restype=w.BOOL
    root=Path(root)
    last_diagnostic=[None]
    def diagnostic(lines):
        message='\n'.join(lines)+'\n'
        if message != last_diagnostic[0]:
            last_diagnostic[0]=message
            try:
                (root/'bt_gui_controls.txt').write_text(message,encoding='utf-8')
            except OSError:
                pass

    def string(hwnd, get):
        buf = c.create_unicode_buffer(512)
        get(hwnd,buf,len(buf))
        return buf.value

    def edit_text(hwnd):
        # GetWindowText cannot retrieve edit controls in another process.
        buf=c.create_unicode_buffer(512); result=c.c_size_t()
        ok=user.SendMessageTimeoutW(hwnd,0x000D,len(buf),c.cast(buf,c.c_void_p).value,0x0002,500,c.byref(result))
        return buf.value if ok else None

    def rect(hwnd):
        r = w.RECT()
        return r if user.GetWindowRect(hwnd,c.byref(r)) else None

    def find_edit():
        mains=[]; lines=[]
        @callback
        def top(hwnd,_):
            title=string(hwnd,user.GetWindowTextW)
            if job.lower() in title.lower():
                lines.append(f'Fenster {hwnd}: {title!r}, sichtbar={bool(user.IsWindowVisible(hwnd))}, aktiv={bool(user.IsWindowEnabled(hwnd))}')
                if ('ansys' in title.lower() and 'utility menu' in title.lower()
                        and user.IsWindowVisible(hwnd) and user.IsWindowEnabled(hwnd)):
                    mains.append(hwnd)
            return True
        user.EnumWindows(top,0)
        if len(mains)!=1:
            diagnostic(lines+[f'Eindeutige Utility-Menüs: {len(mains)}']); return None
        main=mains[0]; outer=rect(main)
        if outer is None: return None
        edits=set(); combos=set()
        def candidate(hwnd, group):
            if not hwnd or not user.IsWindowVisible(hwnd) or not user.IsWindowEnabled(hwnd): return
            cls=string(hwnd,user.GetClassNameW).lower()
            if cls!='edit' and not cls.startswith('richedit'): return
            r=rect(hwnd)
            if r is None or not 0 <= r.top-outer.top <= 220 or r.right-r.left < 150: return
            value=edit_text(hwnd)
            lines.append(f'Eingabe {hwnd}: {string(hwnd,user.GetClassNameW)}, Breite={r.right-r.left}, y={r.top-outer.top}, leer={value is not None and not value.strip()}')
            if value is not None and not value.strip(): group.add(hwnd)
        @callback
        def child(hwnd,_):
            if not user.IsWindowVisible(hwnd): return True
            cls=string(hwnd,user.GetClassNameW).lower()
            r=rect(hwnd)
            if r is not None and 0 <= r.top-outer.top <= 220 and r.right-r.left >= 100:
                lines.append(f'Control {hwnd}: {cls}, Breite={r.right-r.left}, y={r.top-outer.top}, aktiv={bool(user.IsWindowEnabled(hwnd))}')
            if cls.startswith('combobox'):
                info=ComboBoxInfo(); info.cbSize=c.sizeof(info)
                if user.GetComboBoxInfo(hwnd,c.byref(info)):
                    candidate(info.hwndItem,combos)
            elif cls=='edit' or cls.startswith('richedit'):
                candidate(hwnd,edits)
            return True
        user.EnumChildWindows(main,child,0)
        # Prefer an unambiguous editable command-history combo; otherwise accept
        # only a unique empty edit. Never send global keyboard events.
        choice=choose_edit(combos,edits)
        diagnostic(lines+[f'Combo-Kandidaten: {sorted(combos)}; Edit-Kandidaten: {sorted(edits)}; Auswahl: {choice}'])
        return choice

    def submit(hwnd, command):
        if find_edit()!=hwnd or not user.IsWindow(hwnd): return False
        buf=c.create_unicode_buffer(command); result=c.c_size_t()
        ok=user.SendMessageTimeoutW(hwnd,0x000C,0,c.cast(buf,c.c_void_p).value,0x0002,1500,c.byref(result))
        if not ok or not result.value or edit_text(hwnd)!=command: return False
        # Post key events to this edit only; Windows' message loop translates Return.
        if not user.PostMessageW(hwnd,0x0100,13,0x001C0001): return False
        user.PostMessageW(hwnd,0x0101,13,0xC01C0001)
        return True
    return find_edit, submit
