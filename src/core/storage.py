# -*- coding: utf-8 -*-
"""数据文件读写公共件（架构 §7）。

注意：各模块自带 store.py，落盘格式由模块负责。本文件提供的是**通用**能力：
    - 统一路径约定 data/<module>_daily.csv、data/<module>_state.json
    - 原子写（.tmp + os.replace），避免断电留半截
    - CSV 用 utf-8-sig（Excel 直接打开不乱码）
main 与 UI 用它读取，模块可以不用。
"""

import csv
import json
import os


class Storage:
    def __init__(self, data_dir):
        self.data_dir = os.path.abspath(data_dir)

    # -- 路径 ------------------------------------------------------------
    def ensure(self):
        os.makedirs(self.data_dir, exist_ok=True)
        return self.data_dir

    def path(self, *parts):
        return os.path.join(self.data_dir, *parts)

    def daily_path(self, module):
        return self.path("%s_daily.csv" % module)

    def state_path(self, module):
        return self.path("%s_state.json" % module)

    def list_files(self):
        """data/ 下的文件清单，供 UI 的"打开数据目录"与体检用。"""
        try:
            return sorted(
                os.path.join(self.data_dir, n)
                for n in os.listdir(self.data_dir)
                if os.path.isfile(os.path.join(self.data_dir, n))
            )
        except OSError:
            return []

    # -- CSV -------------------------------------------------------------
    def read_csv(self, path):
        try:
            with open(path, "r", encoding="utf-8-sig", newline="") as fh:
                return list(csv.DictReader(fh))
        except (FileNotFoundError, OSError, csv.Error):
            return []

    def write_csv(self, path, fields, rows):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8-sig", newline="") as fh:
                writer = csv.DictWriter(fh, fieldnames=fields)
                writer.writeheader()
                writer.writerows(rows)
            os.replace(tmp, path)
        except OSError:
            _drop(tmp)
            raise
        return path

    def latest_row(self, path):
        """取日期最大的一行（用于 UI 显示"最近一天"）。"""
        rows = self.read_csv(path)
        if not rows:
            return None
        return max(rows, key=lambda r: r.get("date") or "")

    # -- JSON ------------------------------------------------------------
    def read_json(self, path):
        try:
            with open(path, "r", encoding="utf-8-sig") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else None
        except (FileNotFoundError, OSError, ValueError):
            return None

    def write_json(self, path, payload):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        except OSError:
            _drop(tmp)
            raise
        return path


def _drop(path):
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError:
        pass
