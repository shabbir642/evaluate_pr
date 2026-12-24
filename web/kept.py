"""Answers that are kept in memory for a while. Safe to use from many threads."""
import concurrent.futures
import threading
import time


class Kept:
    """
    What `ask` answered, for `seconds` (or seconds(answer)). When many threads want the same thing at once, one asks
    and the others wait for it. After drop(), nothing is used that was asked before.
    """

    def __init__(self, seconds, most=5000):
        self._seconds, self._most, self._lock = seconds, most, threading.Lock()
        self._answers = {}          # key -> (until, answer)
        self._asking = {}           # key -> the Future of whoever asks right now

    def get(self, key, ask):
        with self._lock:
            until, answer = self._answers.get(key, (0.0, None))
            if time.monotonic() < until:
                return answer
            asking = self._asking.get(key)
            if asking is None:
                mine = self._asking[key] = concurrent.futures.Future()
        if asking is not None:
            return asking.result()
        try:
            answer = ask()
        except BaseException as e:
            with self._lock:
                if self._asking.get(key) is mine:
                    del self._asking[key]
            mine.set_exception(e)
            raise
        seconds = self._seconds(answer) if callable(self._seconds) else self._seconds
        with self._lock:
            if self._asking.get(key) is mine:       # else it was dropped meanwhile, and this may be from before that
                del self._asking[key]
                if len(self._answers) >= self._most:
                    self._answers.clear()
                if seconds > 0:
                    self._answers[key] = (time.monotonic() + seconds, answer)
        mine.set_result(answer)
        return answer

    def peek(self, key):
        """The answer if we have one, else None."""
        with self._lock:
            until, answer = self._answers.get(key, (0.0, None))
            return answer if time.monotonic() < until else None

    def drop(self, key):
        with self._lock:
            self._answers.pop(key, None)
            self._asking.pop(key, None)

    def clear(self):
        with self._lock:
            self._answers.clear()
            self._asking.clear()
