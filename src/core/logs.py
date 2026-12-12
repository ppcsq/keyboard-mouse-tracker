# -*- coding: utf-8 -*-
"""日志：只留一个不落盘的 logger。

运行期排障走托盘「诊断信息」，原生崩溃走 crash.txt，日常 INFO/WARN 不留文件。
pythonw 下 sys.stderr 为 None，不能挂 StreamHandler，否则每条日志都会抛异常。
"""

import logging

LEVELS = {"debug": logging.DEBUG, "info": logging.INFO,
          "warn": logging.WARNING, "warning": logging.WARNING,
          "error": logging.ERROR}


def setup(level="warn", log_dir=None, name="keyboard-mouse-tracker"):
    logger = logging.getLogger(name)
    logger.setLevel(LEVELS.get(str(level).lower(), logging.WARNING))
    logger.propagate = False
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass
    logger.addHandler(logging.NullHandler())
    return logger
