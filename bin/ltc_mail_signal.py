"""Watch SQLite rollback journal directory changes on macOS."""
from contextlib import contextmanager
import os
import select
import time


@contextmanager
def mail_signal(storage):
    """Register before taking the first snapshot to cover concurrent commits."""
    if not hasattr(select, 'kqueue'):
        yield time.sleep
        return
    try:
        queue = select.kqueue()
    except OSError:
        yield time.sleep
        return
    watched, fd = None, None

    def arm():
        nonlocal watched, fd
        path = storage if storage.is_dir() else storage.parent
        if path == watched:
            return False
        new = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            queue.control([select.kevent(new, filter=select.KQ_FILTER_VNODE,
                                         flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                                         fflags=select.KQ_NOTE_WRITE | select.KQ_NOTE_RENAME |
                                         select.KQ_NOTE_DELETE | select.KQ_NOTE_REVOKE)], 0)
        except OSError:
            os.close(new)
            raise
        if fd is not None:
            os.close(fd)
        watched, fd = path, new
        return True

    def wait(seconds):
        nonlocal watched
        try:
            # If the mailbox was just created, subscribe and rescan straight away.
            if arm():
                return
            for event in queue.control(None, 1, seconds):
                if event.fflags & (select.KQ_NOTE_RENAME | select.KQ_NOTE_DELETE | select.KQ_NOTE_REVOKE):
                    watched = None
        except OSError:
            watched = None
            time.sleep(seconds)

    try:
        try:
            arm()
        except OSError:
            pass
        yield wait
    finally:
        if fd is not None:
            os.close(fd)
        queue.close()
