"""Start point of FWres.exe (see fwres.spec).

It lives outside the package on purpose: a script inside `fwres/` puts that
folder on sys.path, where types.py would shadow the standard library's.
"""
import sys

from fwres.app import main

if __name__ == "__main__":
    sys.exit(main())
