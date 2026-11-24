"""Prints a local HTML file to PDF with Qt WebEngine in a separate process (started by core/office_pdf.py).

Usage: python pdf_render.py <html_path> <pdf_path> [timeout_sec]
Result: one line "SAIJSON:" + JSON {"ok": true} or {"error": ...}; any other Qt output is ignored.
JavaScript is off and every request except the HTML file itself and data: URLs is blocked: the page is written by
a model, and pictures are already embedded as data URLs, so nothing has to be loaded from the network or the disk.
"""
import json
import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS", "--disable-gpu --disable-logging")

MARGIN_MM = 15


def emit(payload: dict):
    sys.stdout.buffer.write(("SAIJSON:" + json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
    sys.stdout.buffer.flush()


def main() -> int:
    if len(sys.argv) < 3:
        emit({"error": "usage: pdf_render.py <html_path> <pdf_path> [timeout_sec]"})
        return 2
    html_path = Path(sys.argv[1]).resolve()
    pdf_path = str(Path(sys.argv[2]).resolve())
    timeout_ms = int(float(sys.argv[3]) * 1000) if len(sys.argv) > 3 else 60_000

    from PySide6.QtCore import QMarginsF, QTimer, QUrl
    from PySide6.QtGui import QPageLayout, QPageSize
    from PySide6.QtWebEngineCore import (QWebEnginePage, QWebEngineProfile, QWebEngineSettings,
                                         QWebEngineUrlRequestInterceptor)
    from PySide6.QtWidgets import QApplication

    class Guard(QWebEngineUrlRequestInterceptor):
        def interceptRequest(self, info):
            target = info.requestUrl()
            if target.scheme() in ("data", "about"):
                return
            if target.isLocalFile() and Path(target.toLocalFile()).resolve() == html_path:
                return
            info.block(True)

    app = QApplication(sys.argv[:1])
    profile = QWebEngineProfile()          # in-memory profile: no cookies or cache on disk
    guard = Guard()
    profile.setUrlRequestInterceptor(guard)
    page = QWebEnginePage(profile)
    settings = page.settings()
    settings.setAttribute(QWebEngineSettings.WebAttribute.JavascriptEnabled, False)
    settings.setAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessRemoteUrls, False)
    result: dict = {}

    def finish(payload: dict):
        if not result:
            result.update(payload)
            app.quit()

    def on_load(ok: bool):
        if not ok:
            finish({"error": "the page did not load"})
            return
        layout = QPageLayout(QPageSize(QPageSize.PageSizeId.A4), QPageLayout.Orientation.Portrait,
                             QMarginsF(MARGIN_MM, MARGIN_MM, MARGIN_MM, MARGIN_MM), QPageLayout.Unit.Millimeter)
        page.printToPdf(pdf_path, layout)

    def on_printed(path: str, ok: bool):
        finish({"ok": True} if ok else {"error": "printing to PDF failed"})

    page.loadFinished.connect(on_load)
    page.pdfPrintingFinished.connect(on_printed)
    QTimer.singleShot(timeout_ms, lambda: finish({"error": f"timeout {timeout_ms // 1000} s"}))
    page.load(QUrl.fromLocalFile(str(html_path)))
    app.exec()
    emit(result or {"error": "no result"})
    page.deleteLater()
    del page, profile
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    os._exit(code)   # WebEngine sometimes hangs on a normal exit; the result has already been printed
