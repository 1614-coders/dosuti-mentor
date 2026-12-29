"""One local macOS vnode fence for all the inputs of a lecture operation."""
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
import os
import select

active = ContextVar('lecture_inputs', default=None)


class Fence(ExitStack):
    def __init__(self):
        super().__init__()
        self.queue = select.kqueue()
        self.callback(self.queue.close)
        self.pins = {}
        self.names = {}
        self.absent = set()
        self.video = None
        self.verified_hashes = {}

    def watch(self, fd, *, directory=False, missing=False):
        info = os.fstat(fd)
        key = (info.st_dev, info.st_ino, missing)
        if key not in self.pins:
            copy = os.dup(fd)
            self.callback(os.close, copy)
            # Permission changes on any ancestor can invalidate an earlier window.
            # Only absence checks depend on unrelated directory entry changes.
            flags = (select.KQ_NOTE_DELETE | select.KQ_NOTE_RENAME |
                     select.KQ_NOTE_REVOKE | select.KQ_NOTE_ATTRIB)
            if not directory or missing:
                flags |= (select.KQ_NOTE_WRITE | select.KQ_NOTE_EXTEND |
                          select.KQ_NOTE_LINK)
            event = select.kevent(copy, filter=select.KQ_FILTER_VNODE,
                                  flags=select.KQ_EV_ADD, fflags=flags)
            self.queue.control([event], 0, 0)
            self.pins[key] = copy
        return self.pins[key]

    def bind(self, name, fd):
        pinned = self.watch(fd)
        if self.names.setdefault(name, pinned) != pinned:
            raise ValueError('Lecture snapshot entry replaced')
        return pinned

    def expect_absent(self, parent, name):
        self.absent.add((self.watch(parent, directory=True), name))
        self.check_absent(parent, name)

    @staticmethod
    def check_absent(parent, name):
        try:
            os.stat(name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return
        raise ValueError('Previously absent lecture evidence appeared')

    def check(self):
        for parent, name in self.absent:
            self.check_absent(parent, name)
        self.check_events()

    def check_events(self):
        if self.queue.control(None, 1, 0):
            raise ValueError('Lecture snapshot changed during verification')

    @contextmanager
    def collecting(self):
        token = active.set(self)
        try:
            yield
        finally:
            active.reset(token)
