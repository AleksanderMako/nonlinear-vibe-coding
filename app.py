"""Desktop launcher: starts the local server and opens it in a native window."""
import os
import signal
import sys
import threading
import webbrowser

import server

# A clean stop (SIGTERM, Ctrl-C) exits through atexit, which marks this app instance stopped.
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
    webview.start()
