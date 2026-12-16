"""Invoke the viewer's own BT_PLOT toolbar button after the GUI is ready.
No command-field focus, keyboard injection, fixed HWND, or startup Tcl timer.
Only the uniquely named foreground viewer may receive a click.
"""
from pathlib import Path
import time


def choose_tk_prompt(outer, children, scale=1.0):
    """Find the narrow Tk input field in the upper command strip.
    children: (handle, class, (left, top, right, bottom)).
    Overlapping wrappers are normal for Tk; different fields are ambiguous.
    """
    left, top, right, bottom = outer
    width = right-left
    candidates = []
    for hwnd, cls, r in children:
        x,y,w,h = r[0]-left,r[1]-top,r[2]-r[0],r[3]-r[1]
        if (cls.lower() == 'tkchild' and .06*width <= x <= .35*width
                and 40*scale <= y <= 110*scale and 12*scale <= h <= 42*scale
                and .35*width <= w <= .85*width):
            candidates.append((w*h, hwnd, r))
    if not candidates:
        return None
    candidates.sort()
    _, handle, r = candidates[0]
    point = (r[0]+(r[2]-r[0])//4, (r[1]+r[3])//2)
    if any(not (a[0]<=point[0]<a[2] and a[1]<=point[1]<a[3]) for _,_,a in candidates):
        return None
    return handle, point, r



def choose_bt_plot(outer, buttons):
    """Return (handle, center, rect, method) for the viewer toolbar.

    buttons are (handle, rect, caption). Owner-drawn Tk buttons may expose no
    caption. In that case accept only the standard five-button toolbar shape
    observed in the supplied MAPDL logs and screenshots: SAVE_DB, RESUM_DB,
    QUIT, POWRGRPH, BT_PLOT. Reject custom/ambiguous layouts or contradictory
    captions. Geometry is relative and scaled by button height, not fixed pixels.
    """
    left, top, right, bottom = outer
    if right <= left or bottom <= top:
        return None
    usable = [(h,r,str(t or '').strip().replace('&','').upper()) for h,r,t in buttons
              if left <= r[0] < r[2] <= right and top <= r[1] < r[3] <= bottom
              and r[1]-top < .30*(bottom-top)]
    def result(b, method):
        h,r,_=b
        return h, ((r[0]+r[2])//2,(r[1]+r[3])//2), r, method
    named = [b for b in usable if b[2]=='BT_PLOT']
    if named:
        return result(named[0], 'caption') if len(named)==1 else None
    # The current startup script adds BT_PLOT to the default toolbar. The
    # observed five-button row is distinct from the upper icon strip and the
    # right vertical graphics toolbar. No guessing on a different layout.
    expected=('SAVE_DB','RESUM_DB','QUIT','POWRGRPH','BT_PLOT')
    ratios=(122/47,137/47,77/47,137/47,122/47)
    matches={}
    for first in usable:
        r=first[1]; ht=r[3]-r[1]
        if ht<15 or ht>100 or not 0 <= r[0]-left <= .8*ht:
            continue
        if not 3.2*ht <= r[1]-top <= 5.8*ht:
            continue
        row=sorted((b for b in usable if abs(b[1][1]-r[1])<=.12*ht
                    and abs(b[1][3]-r[3])<=.12*ht),key=lambda b:b[1][0])
        if len(row)!=5 or row[0]!=first:
            continue
        if any(b[2] and b[2]!=label for b,label in zip(row,expected)):
            continue
        if any(abs((b[1][2]-b[1][0])/ht-ratio)>.18 for b,ratio in zip(row,ratios)):
            continue
        if any(not 0 <= (b[1][0]-a[1][2])/ht <= .25 for a,b in zip(row,row[1:])):
            continue
        matches[row[-1][0]]=result(row[-1],'standard-toolbar-geometry')
    return next(iter(matches.values())) if len(matches)==1 else None

def dispatch_when_ready(root, find_prompt, submit, *, timeout=60, settle=2,
                        clock=time.monotonic, sleep=time.sleep):
    root = Path(root)
    end = clock()+timeout
    stable = None
    since = clock()
    while clock()<end:
        # If BT_PLOT was clicked manually, never submit another load.
        if (root/'bt_loaded.flag').exists():
            return 'Ansichtsskript bereits beendet; Darstellung pruefen.'
        candidate = find_prompt()
        if candidate is None or candidate != stable:
            stable = candidate
            since = clock()
        elif clock()-since >= settle and find_prompt()==candidate:
            if (root/'bt_loaded.flag').exists():
                return 'Ansichtsskript bereits beendet; Darstellung pruefen.'
            if not submit(candidate, '/INPUT,view,inp'):
                return 'BT_PLOT nicht sicher anklickbar; bitte manuell anklicken.'
            end = clock()+timeout
            while clock()<end:
                if (root/'bt_loaded.flag').exists():
                    return 'GUI-Ansichtsskript beendet; Darstellung in MAPDL pruefen.'
                sleep(.25)
            return 'BT_PLOT angeklickt, Skriptende nicht bestaetigt; MAPDL-Meldungen pruefen.'
        sleep(.25)
    return 'BT_PLOT nicht eindeutig im Vordergrund; bitte manuell anklicken.'


def dispatch_view(process, job, root):
    root=Path(root)
    def status(msg):
        (root/'bt_view_status.txt').write_text(msg+'\n', encoding='utf-8')
    try:
        status('Warte auf MAPDL-GUI; bitte Fenster im Vordergrund lassen.')
        find, submit = _win_toolbar(job, root, process)
        status(dispatch_when_ready(root, find, submit))
    except Exception as exc:
        status(f'GUI-Ansicht nicht automatisch gestartet: {exc}; BT_PLOT anklicken.')



def _win_toolbar(job, root, process):
    import ctypes as c
    from ctypes import wintypes as w
    u=c.WinDLL('user32', use_last_error=True)
    cb=c.WINFUNCTYPE(w.BOOL,w.HWND,w.LPARAM)
    def bind(name, args, restype=w.BOOL):
        fn=getattr(u,name); fn.argtypes=args; fn.restype=restype; return fn
    # A worker-local DPI context makes GetWindowRect, WindowFromPoint and the
    # physical cursor agree even for a DPI-unaware MAPDL on a scaled display.
    if hasattr(u,'SetThreadDpiAwarenessContext'):
        set_dpi=bind('SetThreadDpiAwarenessContext',[c.c_void_p],c.c_void_p)
        set_dpi(c.c_void_p(-4))  # PER_MONITOR_AWARE_V2; thread ends after dispatch
    enum=bind('EnumWindows',[cb,w.LPARAM]); enum_child=bind('EnumChildWindows',[w.HWND,cb,w.LPARAM])
    title=bind('GetWindowTextW',[w.HWND,w.LPWSTR,c.c_int],c.c_int)
    cls=bind('GetClassNameW',[w.HWND,w.LPWSTR,c.c_int],c.c_int)
    visible=bind('IsWindowVisible',[w.HWND]); enabled=bind('IsWindowEnabled',[w.HWND])
    get_rect=bind('GetWindowRect',[w.HWND,c.POINTER(w.RECT)])
    foreground=bind('GetForegroundWindow',[],w.HWND)
    ancestor=bind('GetAncestor',[w.HWND,w.UINT],w.HWND)
    at_point=bind('WindowFromPoint',[w.POINT],w.HWND)
    child_of=bind('IsChild',[w.HWND,w.HWND])
    key_state=bind('GetAsyncKeyState',[c.c_int],c.c_short)
    cursor=bind('SetCursorPos',[c.c_int,c.c_int]); get_cursor=bind('GetCursorPos',[c.POINTER(w.POINT)])
    mouse=bind('mouse_event',[w.DWORD,w.DWORD,w.DWORD,w.DWORD,c.c_size_t],None)
    send_timeout=bind('SendMessageTimeoutW',[w.HWND,w.UINT,w.WPARAM,w.LPARAM,w.UINT,w.UINT,c.POINTER(c.c_size_t)],w.LPARAM)
    root=Path(root)
    def note(message):
        with (root/'bt_dispatch_detail.txt').open('a',encoding='utf-8') as f:
            f.write(message+'\n')
    def text(h,fn):
        buf=c.create_unicode_buffer(512); fn(h,buf,len(buf));return buf.value
    def caption(h):
        # Cross-process GetWindowText does not reliably read child controls.
        buf=c.create_unicode_buffer(256); got=c.c_size_t()
        ok=send_timeout(h,0x000D,len(buf),c.addressof(buf),0x0003,100,c.byref(got))
        return buf.value if ok else ''
    def rect(h):
        r=w.RECT()
        return (r.left,r.top,r.right,r.bottom) if get_rect(h,c.byref(r)) else None
    def find():
        # Some MAPDL launchers may exit while their viewer child is still alive.
        # The unique job-name title and foreground HWND are the identity checks.
        main=[]
        @cb
        def visit(h,_):
            t=text(h,title).lower()
            if ('('+job.lower()+')') in t and 'utility menu' in t and 'ansys' in t and visible(h) and enabled(h):main.append(h)
            return True
        enum(visit,0)
        if len(main)!=1:return None
        h=main[0]; outer=rect(h)
        if not outer or foreground()!=h:return None
        items=[]; buttons=[]
        @cb
        def visit_child(ch,_):
            r=rect(ch)
            if visible(ch) and enabled(ch) and r:
                name=text(ch,cls); items.append((ch,name,r))
                if name.lower()=='button' and r[1]-outer[1]<.30*(outer[3]-outer[1]):
                    buttons.append((ch,r,caption(ch)))
            return True
        enum_child(h,visit_child,0)
        choice=choose_bt_plot(outer,buttons)
        (root/'bt_gui_controls.txt').write_text(f'Fenster {h}: {outer}; BT_PLOT-Auswahl: {choice}\n'+'\n'.join(map(str,buttons))+'\n--- Controls ---\n'+'\n'.join(map(str,items))+'\n',encoding='utf-8')
        if not choice:return None
        ch,point,r,method=choice
        actual=at_point(w.POINT(*point))
        if not actual or ancestor(actual,2)!=h or not (actual==ch or child_of(ch,actual)):return None
        return h,ch,point,r,method
    def submit(candidate,command):
        # The command is already bound to BT_PLOT by start.ans. No keystrokes.
        if find()!=candidate:
            note('Auswahl vor Klick geaendert.');return False
        h,ch,point,r,method=candidate
        if (root/'bt_loaded.flag').exists():return True
        if any(key_state(k)&0x8000 for k in (0x10,0x11,0x12,1,2)):
            note('Tastatur/Maus aktiv; kein Klick.');return False
        old=w.POINT()
        if not get_cursor(c.byref(old)) or not cursor(*point):
            note('Cursor konnte nicht positioniert werden.');return False
        try:
            actual=at_point(w.POINT(*point)); now=w.POINT()
            if (foreground()!=h or not get_cursor(c.byref(now)) or (now.x,now.y)!=point
                or not actual or ancestor(actual,2)!=h or not (actual==ch or child_of(ch,actual))
                or not visible(ch) or not enabled(ch) or rect(ch)!=r):
                note(f'Klickpruefung fehlgeschlagen: Ziel={ch}, Hit={actual}, Position={point}, Ist={(now.x,now.y)}.');return False
            if (root/'bt_loaded.flag').exists():return True
            note(f'BT_PLOT Klick: Ziel={ch}, Methode={method}, Position={point}.')
            if foreground()!=h or at_point(w.POINT(*point))!=actual:return False
            mouse(2,0,0,0,0);mouse(4,0,0,0,0)
            time.sleep(.15)
            return True
        finally:
            now=w.POINT()
            if get_cursor(c.byref(now)) and (now.x,now.y)==point:cursor(old.x,old.y)
    return find,submit
