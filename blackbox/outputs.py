"""Independent GPIO timing keeps alarms bounded even when acquisition stalls."""

import logging
from threading import Condition, Thread
from time import monotonic


LOG = logging.getLogger(__name__)
COLORS = {"OFF": (False, False, False), "GREEN": (False, True, False),
          "BLUE": (False, False, True), "YELLOW": (True, True, False), "RED_FLASH": (True, False, False)}


class HardwareOutput:
    def __init__(self, write, clock=monotonic):
        self.write, self.clock = write, clock
        self.condition = Condition()
        self.led, self.deadline = "OFF", None
        self.phase_start = self.clock()
        self.closed, self.failure = False, None
        self.last = None
        self.write(False, False, False, False)
        self.thread = Thread(target=self.run, name="alarm-output", daemon=True)
        self.thread.start()

    def set(self, led, deadline=None):
        if led not in COLORS:
            raise ValueError(f"未知灯色 {led}")
        with self.condition:
            if self.failure is not None:
                raise RuntimeError("声光输出失败") from self.failure
            if self.closed:
                raise RuntimeError("声光输出已关闭")
            now = self.clock()
            deadline = deadline if deadline is not None and deadline > now else None
            if self.last is not None and (led, deadline) == (self.led, self.deadline):
                return
            if self.led != led:
                self.phase_start = now
            self.led = led
            self.deadline = deadline
            # 正常结束立即关声，不等待定时线程下一次调度。
            self.apply(now)
            self.condition.notify()

    def apply(self, now):
        on = int(max(0, now - self.phase_start) / 0.25) % 2 == 0
        color = COLORS[self.led] if self.led != "RED_FLASH" or on else COLORS["OFF"]
        buzzing = self.deadline is not None and now < self.deadline and on
        state = (*color, buzzing)
        if state != self.last:
            self.last = None
            self.write(*state)
            self.last = state

    def run(self):
        try:
            with self.condition:
                while not self.closed:
                    now = self.clock()
                    self.apply(now)
                    blinking = self.led == "RED_FLASH" or self.deadline is not None and now < self.deadline
                    timeout = 0.25 - (now - self.phase_start) % 0.25 if blinking else None
                    if self.deadline is not None and now < self.deadline:
                        timeout = min(timeout, self.deadline - now)
                    self.condition.wait(timeout)
        except Exception as error:
            with self.condition:
                self.failure = error
            LOG.exception("声光线程终止")
        finally:
            try:
                self.write(False, False, False, False)
            except OSError:
                LOG.exception("关闭声光输出失败")

    def close(self):
        with self.condition:
            self.closed = True
            self.condition.notify()
        self.thread.join()
