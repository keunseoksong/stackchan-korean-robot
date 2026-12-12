# -*- coding: utf-8 -*-
"""낭독기 단독 실행 — 오버레이와 프로세스를 분리한다.

오버레이는 soundcard(COM)를 마이크 스레드에서 쓰기 때문에, 같은 프로세스에서
낭독기 창을 만들면 GC가 엉뚱한 스레드에서 COM을 해제하며 크래시한다
(실측: access violation, OleInitialize 0x80010106).
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from PySide6.QtWidgets import QApplication  # noqa: E402

import reader_ui  # noqa: E402


def main() -> int:
    app = QApplication(sys.argv)
    w = reader_ui.ReaderWindow(None)
    w.show()
    w.raise_()
    w.activateWindow()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
