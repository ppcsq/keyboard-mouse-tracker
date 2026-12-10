# -*- coding: utf-8 -*-
"""进程内事件总线（架构 §5）。

设计约束（来自架构文档，勿改）：
    1. 单线程同步分发，回调必须 < 100 µs。订阅者需要重计算的，自行入队到自有线程。
    2. 任一订阅者抛异常，必须被捕获并记录，不得中断其他订阅者，
       更不能让钩子回调超时（超时会被 Windows 静默摘除钩子）。
    3. `topics` 采用惰性建键：没有订阅者就没有该键。
       键盘模块据此判断"是否存在 HookHost 提供 key.press"，不得预先注册空主题，
       否则会造成 hook 模式误判为可用（曾经的真实 bug）。
"""

import threading


class EventBus:
    def __init__(self, logger=None, max_errors=50):
        self._lock = threading.RLock()
        self._topics = {}                 # topic -> [handler, ...]
        self._logger = logger
        self._errors = []                 # [(topic, repr(exc)), ...]
        self._max_errors = max_errors
        self._publish_count = 0

    # -- 订阅 ------------------------------------------------------------
    def subscribe(self, topic, handler):
        """订阅主题。返回 handler 便于链式使用。同一 handler 重复订阅只保留一份。"""
        if not callable(handler):
            raise TypeError("handler 必须可调用")
        with self._lock:
            handlers = self._topics.setdefault(topic, [])
            for existing in handlers:
                if existing is handler:
                    return handler
            handlers.append(handler)
        return handler

    def unsubscribe(self, topic, handler=None):
        """退订。

        兼容两种调用：unsubscribe(topic, handler) 与 unsubscribe(handler)。
        后者是模块在退订失败时的兜底写法，必须支持，否则会抛 TypeError。
        """
        if handler is None and callable(topic):
            return self._unsubscribe_all(topic)
        with self._lock:
            handlers = self._topics.get(topic)
            if not handlers:
                return 0
            before = len(handlers)
            self._topics[topic] = [h for h in handlers if h is not handler]
            if not self._topics[topic]:
                del self._topics[topic]
            return before - len(self._topics.get(topic, ()))

    def _unsubscribe_all(self, handler):
        removed = 0
        with self._lock:
            for topic in list(self._topics):
                handlers = self._topics[topic]
                kept = [h for h in handlers if h is not handler]
                removed += len(handlers) - len(kept)
                if kept:
                    self._topics[topic] = kept
                else:
                    del self._topics[topic]
        return removed

    def clear(self):
        with self._lock:
            self._topics.clear()

    # -- 查询 ------------------------------------------------------------
    @property
    def topics(self):
        """当前有订阅者的主题。返回副本，避免调用方改动内部结构。"""
        with self._lock:
            return {t: tuple(h) for t, h in self._topics.items() if h}

    def has_subscribers(self, topic):
        with self._lock:
            return bool(self._topics.get(topic))

    def subscriber_count(self, topic):
        with self._lock:
            return len(self._topics.get(topic, ()))

    @property
    def errors(self):
        with self._lock:
            return list(self._errors)

    @property
    def publish_count(self):
        return self._publish_count

    # -- 分发 ------------------------------------------------------------
    def publish(self, topic, payload=None):
        """同步分发。返回成功调用的订阅者数量。

        异常绝不上抛：钩子或定时器线程里抛异常会导致采集线程序列化死亡，
        而"静默停止统计"是本项目最需要避免的故障形态（架构 §11）。
        """
        with self._lock:
            handlers = tuple(self._topics.get(topic, ()))
            self._publish_count += 1
        if not handlers:
            return 0

        delivered = 0
        for handler in handlers:
            try:
                handler(payload)
                delivered += 1
            except Exception as exc:       # 单个订阅者失败不影响其余
                self._record_error(topic, exc)
        return delivered

    def _record_error(self, topic, exc):
        with self._lock:
            self._errors.append((topic, repr(exc)))
            if len(self._errors) > self._max_errors:
                del self._errors[0]
        if self._logger is not None:
            try:
                self._logger.warning("订阅者异常 topic=%s: %r", topic, exc)
            except Exception:
                pass
