"""Small process-shared turn lease. No task content or user data in the mapping."""
from __future__ import annotations

import mmap
import os
from uuid import uuid4

from src.safety.kill_switch import is_kill_switch_active, wait_kill_switch_ms
from src.safety.resources import MIN_AVAILABLE_MB, available_mb

ENV_NAME = "SWIFTDESK_TURN_MAPPING"


class TurnFence:
    def __init__(self):
        self.name = "Local\\SwiftDeskTurn_" + uuid4().hex
        self.data = mmap.mmap(-1, 32, tagname=self.name)

    def begin(self):
        self.data[0] = 0
        self.data[2:4] = bytes(2)
        self.data[4:20] = uuid4().bytes
        self.data[0] = 1

    def end(self):
        self.data[0] = 0

    def pause(self, paused):
        self.data[1] = int(paused)


def admit(effect: str = "") -> bool:
    """One serial stdio consumer per provider. Reserve BEFORE a possibly partial action."""
    name = os.environ.get(ENV_NAME)
    if not name:
        return os.environ.get("SWIFTDESK_MANAGED") != "1"
    with mmap.mmap(-1, 32, tagname=name) as data:
        generation = data[4:20]
        while data[1]:
            if not data[0] or wait_kill_switch_ms(16) or available_mb() < MIN_AVAILABLE_MB:
                return False
        if (not data[0] or generation != data[4:20] or is_kill_switch_active()
                or available_mb() < MIN_AVAILABLE_MB):
            return False
        # Only sd_core owns byte 2 and only sd_hcu owns byte 3.
        if effect:
            index = {"text": 2, "new_tab": 3}[effect]
            if data[index]:
                return False
            data[index] = 1
        return True
