"""The desktop program's entry point (comuse.spec builds it; desktop/app.py is the program)."""

import multiprocessing

from desktop.app import run


if __name__ == "__main__":
    # A frozen program that starts a child process with multiprocessing runs this file again.
    multiprocessing.freeze_support()
    run()
