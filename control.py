"""Shared PAPER controls. Only each watchdog may clear its own transient gate."""
import os
from pathlib import Path

TRANSIENT = {'observer': 'AUTO_OBSERVER', 'watchdog': 'AUTO_WATCHDOG'}

def directory(root):
    return Path(os.environ.get('PAPER_CONTROL_DIR', str(root)))

def manual_paused(root):
    p = directory(root)
    return (p/'PAUSED').exists() or (p/'CLOSE').exists()

def closing(root): return (directory(root)/'CLOSE').exists()

def blockers(root):
    p = directory(root)
    return [n for n in ('PAUSED','CLOSE','HARD_FAULT',*TRANSIENT.values()) if (p/n).exists()]

def paused(root): return bool(blockers(root))

def safety(root, owner, blocked):
    p = directory(root); p.mkdir(parents=True, exist_ok=True)
    f = p/TRANSIENT[owner]
    old = f.exists()
    if blocked: f.touch()
    else: f.unlink(missing_ok=True)
    return old != blocked

def hard_fault(root):
    p = directory(root); p.mkdir(parents=True, exist_ok=True)
    (p/'HARD_FAULT').touch()

def request(root, action, state=None):
    p = directory(root); p.mkdir(parents=True, exist_ok=True)
    if action=='pause': (p/'PAUSED').touch()
    elif action=='close':
        (p/'PAUSED').touch(); (p/'CLOSE').touch()
    elif action=='resume':
        if not state: raise ValueError('No observer state yet')
        if (p/'HARD_FAULT').exists(): raise ValueError('Hard fault latched; inspect journal/disk/clock before operator recovery')
        if closing(root) and any(a['position'] for a in state['accounts'].values()): raise ValueError('Close pending or unresolved position; remain paused')
        (p/'CLOSE').unlink(missing_ok=True); (p/'PAUSED').unlink(missing_ok=True)
    else: raise ValueError('Unknown command')
