"""Install Seatbelt in the initialized interpreter before importing project code."""
import ctypes
import os
import sys


def apply_seatbelt(profile):
    library = ctypes.CDLL('/usr/lib/libsandbox.1.dylib')
    sandbox_init = library.sandbox_init
    sandbox_init.argtypes = (ctypes.c_char_p, ctypes.c_uint64, ctypes.POINTER(ctypes.c_char_p))
    sandbox_init.restype = ctypes.c_int
    error = ctypes.c_char_p()
    result = sandbox_init(profile.encode(), 0, ctypes.byref(error))
    if error:
        library.sandbox_free_error.argtypes = (ctypes.c_char_p,)
        library.sandbox_free_error(error)
    if result:
        raise ValueError('Seatbelt refused the Chef test profile')


def main():
    profile, target = sys.argv[1:]
    try:
        apply_seatbelt(profile)
    except (OSError, ValueError):
        sys.exit(125)
    if not target:
        return
    import unittest

    sys.path.insert(0, os.getcwd())
    unittest.main(module=None, argv=['unittest', 'discover', '-s', target])


if __name__ == '__main__':
    main()
