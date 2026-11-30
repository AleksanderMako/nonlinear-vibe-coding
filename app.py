"""Desktop launcher: starts the local server and opens it in a native window."""
import os
import signal
import sys
import threading
import webbrowser

import server

# A clean stop (SIGTERM, Ctrl-C) exits through atexit (Service.stop): scheduler stopped, this
# instance's runs killed, instance marked stopped. Window mode replaces this handler below.
signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))

# Startup: recovery check, migrations, instance registration, legacy import, scan scheduler.
httpd = server.serve(0, entrypoint="app.py --browser" if "--browser" in sys.argv else "app.py")
port = httpd.server_address[1]
threading.Thread(target=httpd.serve_forever, daemon=True).start()
url = f"http://127.0.0.1:{port}"

if "--browser" in sys.argv:
    print(url, flush=True)
    webbrowser.open(url)
    try:
        while True:
            signal.pause()  # the main thread stays interruptible, so the SIGTERM handler runs
    except KeyboardInterrupt:
        pass
else:
    import webview

    class Api:
        def pick_folder(self, start=None):
            """Native folder dialog; returns the chosen path or None."""
            start = start if start and os.path.isdir(os.path.expanduser(start)) else os.path.expanduser("~")
            res = window.create_file_dialog(webview.FOLDER_DIALOG, directory=os.path.expanduser(start))
            return res[0] if res else None

    # text_select: pywebview disables text selection by default, which would break highlight-to-fork.
    window = webview.create_window("Claude Session Forks", url, width=1480, height=940,
                                   min_size=(1000, 600), js_api=Api(), text_select=True)

    # `kill <pid>` / Ctrl-C while the native event loop owns the main thread: a Python signal
    # handler cannot run there (no bytecode executes), so the handler above would never fire and
    # the process would keep running with its runs. The C-level handler still writes the signal
    # number to the wake-up fd; a thread reads it and closes the window, which ends the event
    # loop, this script and, through atexit, the service (scheduler stopped, runs killed,
    # instance marked stopped). Closing the window by hand takes the same path.
    rfd, wfd = os.pipe()
    os.set_blocking(wfd, False)
    signal.set_wakeup_fd(wfd, warn_on_full_buffer=False)
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *a: None)  # a handler must exist for the wake-up fd to be written

    def close_on_signal():
        os.read(rfd, 64)
        window.destroy()  # thread-safe: pywebview dispatches the close to the main thread
    threading.Thread(target=close_on_signal, name="close-on-signal", daemon=True).start()

    # The red close button and Cmd+Q both raise the window's closing event. Cmd+Q then ends the
    # process from Cocoa (NSApplication terminate), which skips Python's atexit, so the service
    # is stopped here, synchronously, before the window goes (idempotent: atexit finds it stopped).
    def on_closing():
        server.SERVICE.stop()
        return True
    window.events.closing += on_closing
    webview.start()
