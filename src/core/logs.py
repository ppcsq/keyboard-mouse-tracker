# -*- coding: utf-8 -*-
"""日志（架构 §12：无新增依赖，仅标准库）。

约束：
    1. pythonw 下没有控制台，sys.stderr 为 None，绝不能无条件加 StreamHandler，
       否则每条日志都会抛 AttributeError。
    2. 日志必须落文件，否则采集线程序列化死亡时用户看不到任何痕迹。
    3. 按大小轮转，避免长期运行把磁盘写满。
"""

import logging
import os
import sys
from logging.handlers import RotatingFileHandler

LEVELS = {"debug": logging.DEBUG, "info": logging.INFO,
          "warn": logging.WARNING, "warning": logging.WARNING,
          "error": logging.ERROR}

MAX_BYTES = 512 * 1024
BACKUP_COUNT = 2


def setup(level="warn", log_dir=None, name="input-tracker"):
    logger = logging.getLogger(name)
    logger.setLevel(LEVELS.get(str(level).lower(), logging.WARNING))
    logger.propagate = False

    # 重复调用不叠加 handler（测试里会多次 setup）
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass

    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(threadName)-10s %(message)s",
                            datefmt="%Y-%m-%d %H:%M:%S")

    if log_dir:
        try:
            os.makedirs(log_dir, exist_ok=True)
            fh = RotatingFileHandler(os.path.join(log_dir, "app.log"),
                                     maxBytes=MAX_BYTES, backupCount=BACKUP_COUNT,
                                     encoding="utf-8", delay=True)
            fh.setFormatter(fmt)
            logger.addHandler(fh)
        except OSError:
            pass

    stream = getattr(sys, "stderr", None)
    if stream is not None:
        sh = logging.StreamHandler(stream)
        sh.setFormatter(fmt)
        logger.addHandler(sh)

    if not logger.handlers:
        logger.addHandler(logging.NullHandler())
    return logger
