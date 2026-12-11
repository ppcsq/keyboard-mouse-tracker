# -*- coding: utf-8 -*-
"""配置加载与合并（架构 §8）。

规则：
    - 顶层按模块分段：global / mouse / keyboard
    - 模块只读自己段落，缺失时用该模块 default_config() 兜底并回写文件
    - 未知顶层键一律保留（前向兼容），不报错、不丢弃
    - 写入用 .tmp + os.replace，避免半截文件
"""

import json
import os

from .errors import ConfigError

SCHEMA_VERSION = 1

GLOBAL_DEFAULTS = {
    "sampling_hz": 25,          # A 模块轮询基准频率
    "log_level": "warn",        # debug / info / warn / error
    "paused": False,            # 启动时是否处于暂停状态
    "single_instance": True,    # 防止重复启动导致双倍计数
    # 分时段统计（CR-004）：一个开关管两个模块，装配时由 main 注入模块 cfg。
    # 15 分钟桶 = 作息指纹，默认关闭，由用户显式打开。
    "bucket_enabled": False,
    "bucket_minutes": 15,
}

# 保留键：不属于任何模块，也不允许模块写入
RESERVED_TOP = ("schema_version", "global")

# 全局开关键：唯一来源是 global 段，模块段落里**不落盘**（CR-004 §4.4）。
# 模块 default_config() 仍保留这两项作独立运行/测试的兜底，但写回文件时剔除，
# 避免 config.json 里出现两个同名开关、用户改了却不生效。
GLOBAL_OVERRIDE_KEYS = ("bucket_enabled", "bucket_minutes")


class Config:
    """一个 config.json 的只读视图 + 受控写回。"""

    def __init__(self, path, data, logger=None):
        self.path = path
        self._data = data if isinstance(data, dict) else {}
        self._logger = logger
        self._module_defaults = {}
        self._dirty = False

    # -- 加载 / 保存 ------------------------------------------------------
    @classmethod
    def load(cls, path, logger=None):
        data = {}
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8-sig") as fh:
                    loaded = json.load(fh)
                if isinstance(loaded, dict):
                    data = loaded
                else:
                    raise ConfigError("配置根节点不是对象，已改用默认值")
            except (OSError, ValueError) as exc:
                # 配置损坏不得阻断启动：留档后按默认值继续
                _quarantine(path, logger)
                if logger is not None:
                    logger.warning("配置损坏，已改用默认值: %r", exc)
                data = {}
        else:
            data = {}

        inst = cls(path, data, logger)
        inst._data.setdefault("schema_version", SCHEMA_VERSION)
        g = inst._data.get("global")
        if not isinstance(g, dict):
            g = {}
        merged = dict(GLOBAL_DEFAULTS)
        merged.update(g)
        inst._data["global"] = merged
        return inst

    def save(self, force=False):
        """原子写回。无改动且非强制时跳过，避免无谓写盘。"""
        if not self._dirty and not force:
            return False
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self._data, fh, ensure_ascii=False, indent=2, sort_keys=False)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
        except OSError as exc:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass
            raise ConfigError("配置写入失败: %r" % (exc,))
        self._dirty = False
        return True

    # -- 读取 ------------------------------------------------------------
    @property
    def global_section(self):
        return self._data["global"]

    def section(self, name):
        """返回模块配置段（已与 default_config 合并）。模块只应调用本方法。"""
        if name in RESERVED_TOP:
            raise ConfigError("不得以保留键名作为模块名: %s" % name)
        raw = self._data.get(name)
        merged = dict(self._module_defaults.get(name) or {})
        if isinstance(raw, dict):
            merged.update(raw)
        return merged

    def raw_section(self, name):
        value = self._data.get(name)
        return dict(value) if isinstance(value, dict) else {}

    # -- 注册默认值 ------------------------------------------------------
    def register_module(self, name, defaults):
        """登记模块默认配置，并把缺失键补进文件。返回最终生效的段落。"""
        if name in RESERVED_TOP:
            raise ConfigError("不得以保留键名作为模块名: %s" % name)
        self._module_defaults[name] = dict(defaults or {})

        current = self._data.get(name)
        if not isinstance(current, dict):
            current = {}
        missing = False
        for key, value in (defaults or {}).items():
            if key not in current:
                current[key] = value
                missing = True
        # 全局开关只由 global 段持有，模块段落里的同名键一律剔除（见 GLOBAL_OVERRIDE_KEYS）
        for key in GLOBAL_OVERRIDE_KEYS:
            if key in current:
                current.pop(key)
                missing = True
        # 保留用户写入的未知键，只补缺失项
        self._data[name] = current
        if missing:
            self._dirty = True
        return self.section(name)

    def set_value(self, name, key, value):
        if name in RESERVED_TOP:
            raise ConfigError("不得改写保留键: %s" % name)
        section = self._data.setdefault(name, {})
        if not isinstance(section, dict):
            section = {}
            self._data[name] = section
        if section.get(key) != value:
            section[key] = value
            self._dirty = True

    def set_global(self, key, value):
        if self._data["global"].get(key) != value:
            self._data["global"][key] = value
            self._dirty = True

    @property
    def raw(self):
        """完整内容副本，仅供 main 调试打印。"""
        return json.loads(json.dumps(self._data))


def _quarantine(path, logger=None):
    """把损坏的配置文件改名留档，便于事后排查。"""
    try:
        bad = path + ".bad"
        if os.path.exists(bad):
            os.remove(bad)
        os.replace(path, bad)
        if logger is not None:
            logger.warning("损坏配置已留档: %s", bad)
    except OSError:
        pass
