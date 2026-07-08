"""
input_utils.py — bounded terminal input helpers.

input() has no native timeout, so main.py's scheduler loop can freeze
forever the moment any pipeline stage prompts for input while nobody's at
the keyboard. This module centralizes a bounded version: run input() in a
daemon thread, and stop waiting after timeout_seconds even if the thread
itself is still parked on stdin.

Originally this lived only in bdjobs_source.py (wait_for_enter_with_timeout)
and was never reused by notifier.py, confirmation_sender.py, or
calendar_handler.py — the exact prompts wired into the main thread via
run_agent(), where a hang matters most. Everything now imports from here
instead of re-implementing it.

Caveat: the daemon thread may still be sitting there reading stdin after
the timeout elapses. If you type Enter/text after the timeout already
passed, that keystroke could get consumed by the leftover thread instead
of a later prompt. Not perfect, but reliable enough for "don't hang
forever" purposes.
"""

import threading

DEFAULT_TIMEOUT_SECONDS = 300  # 5 minutes


def wait_for_enter_with_timeout(prompt, timeout_seconds=DEFAULT_TIMEOUT_SECONDS):
    """Blocking input(), but bounded. Returns True if Enter was pressed in
    time, False if it timed out with no response."""
    result = {'pressed': False}

    def _wait():
        try:
            input(prompt)
            result['pressed'] = True
        except Exception:
            pass

    t = threading.Thread(target=_wait, daemon=True)
    t.start()
    t.join(timeout_seconds)
    return result['pressed']


def read_input_with_timeout(prompt, timeout_seconds=DEFAULT_TIMEOUT_SECONDS):
    """Blocking input() that returns the typed string, but bounded.
    Returns the string typed (possibly '') on success, or None if it
    timed out with no input submitted at all."""
    result = {'value': None}

    def _wait():
        try:
            result['value'] = input(prompt)
        except Exception:
            pass

    t = threading.Thread(target=_wait, daemon=True)
    t.start()
    t.join(timeout_seconds)
    return result['value']
