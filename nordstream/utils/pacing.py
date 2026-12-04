import random
import time

from nordstream.utils.log import logger

"""
Timing control.

By default the tool performs every git/CI operation back to back: the branch is
created, the workflow is triggered and the branch is deleted within a couple of
seconds. This module spreads those operations over a more realistic timeline so
the repository activity looks closer to a developer pushing a branch, letting
the pipeline run, then removing the branch later on.

Delays are expressed as (min, max) seconds and drawn from a triangular
distribution so most waits sit in the lower part of the range with occasional
longer ones, instead of a flat uniform spread.
"""

# (min, max) seconds per phase
PROFILES = {
    "fast": {
        "branch_warmup": (20, 90),
        "pre_trigger": (5, 20),
        "pre_cleanup": (15, 60),
        "pre_delete": (30, 180),
    },
    "normal": {
        "branch_warmup": (180, 900),
        "pre_trigger": (10, 60),
        "pre_cleanup": (60, 300),
        "pre_delete": (600, 3600),
    },
    "slow": {
        "branch_warmup": (900, 3600),
        "pre_trigger": (30, 180),
        "pre_cleanup": (300, 900),
        "pre_delete": (3600, 14400),
    },
}

PHASE_LABELS = {
    "branch_warmup": "before committing on the branch",
    "pre_trigger": "before triggering the pipeline",
    "pre_cleanup": "before cleaning up",
    "pre_delete": "before deleting the branch",
}

DEFAULT_PROFILE = "normal"


def formatDuration(seconds):
    seconds = int(round(seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m{seconds % 60:02d}s"
    return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m"


def parseRange(value):
    """
    Parse "min-max" or a single "n" (seconds) into a (min, max) tuple.
    Accepts a 'm' or 'h' suffix on each bound: "5m-30m", "1h-4h".
    """

    def parseBound(bound):
        bound = bound.strip().lower()
        if not bound:
            raise ValueError("empty value")
        multiplier = 1
        if bound[-1] in ("s", "m", "h"):
            multiplier = {"s": 1, "m": 60, "h": 3600}[bound[-1]]
            bound = bound[:-1]
        return int(float(bound) * multiplier)

    parts = str(value).split("-")
    if len(parts) == 1:
        low = high = parseBound(parts[0])
    elif len(parts) == 2:
        low, high = parseBound(parts[0]), parseBound(parts[1])
    else:
        raise ValueError(f"invalid range: {value}")

    if low < 0 or high < 0:
        raise ValueError(f"negative delay: {value}")
    if low > high:
        low, high = high, low

    return low, high


class Pacing:

    enabled = False
    # push an innocuous commit to create the branch before the pipeline commit
    warmupCommit = True
    _ranges = dict(PROFILES[DEFAULT_PROFILE])

    @classmethod
    def setProfile(cls, name):
        name = str(name).strip().lower()

        if name in ("off", "none", "0"):
            cls.enabled = False
            return

        if name not in PROFILES:
            raise ValueError(f"unknown pacing profile '{name}' (available: off, {', '.join(PROFILES)})")

        cls._ranges = dict(PROFILES[name])
        cls.enabled = True

    @classmethod
    def setRange(cls, phase, value):
        if phase not in cls._ranges:
            raise ValueError(f"unknown pacing phase '{phase}'")

        cls._ranges[phase] = parseRange(value)
        cls.enabled = True

    @classmethod
    def getRange(cls, phase):
        return cls._ranges.get(phase, (0, 0))

    @classmethod
    def describe(cls):
        if not cls.enabled:
            return "pacing disabled"

        details = ", ".join(
            f"{phase}={formatDuration(low)}-{formatDuration(high)}" for phase, (low, high) in cls._ranges.items()
        )
        return details

    @classmethod
    def draw(cls, phase):
        low, high = cls.getRange(phase)

        if high <= 0:
            return 0
        if low == high:
            return low

        # mode in the lower third: short waits are common, long ones are not
        return random.triangular(low, high, low + (high - low) * 0.3)

    @classmethod
    def wait(cls, phase, context=None, skippable=False):
        """
        Sleep for a random delay belonging to `phase` and return the number of
        seconds actually waited.

        By default Ctrl-C propagates, so interrupting a wait aborts the run and
        goes straight to the cleanup. With `skippable`, Ctrl-C only shortens the
        current wait: that's what cleanup phases need, as aborting there would
        leave the branch behind.
        """

        if not cls.enabled:
            return 0

        delay = cls.draw(phase)
        if delay <= 0:
            return 0

        label = PHASE_LABELS.get(phase, phase)
        suffix = f" ({context})" if context else ""
        hint = ", Ctrl-C to skip" if skippable else ""
        logger.info(f"Waiting {formatDuration(delay)} {label}{suffix}{hint}")

        return cls._sleep(delay, skippable=skippable)

    @classmethod
    def jitter(cls, base, ratio=0.4):
        """
        Spread a fixed polling interval so repeated API calls don't land on a
        perfectly regular cadence. Returns `base` untouched when disabled.
        """

        if not cls.enabled or base <= 0:
            return base

        return max(1.0, random.uniform(base * (1 - ratio), base * (1 + ratio)))

    @classmethod
    def sleepJittered(cls, base, ratio=0.4):
        delay = cls.jitter(base, ratio)
        time.sleep(delay)
        return delay

    @staticmethod
    def _sleep(delay, skippable=False):
        deadline = time.monotonic() + delay
        nextReport = time.monotonic() + 300

        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return delay

                time.sleep(min(remaining, 1))

                if time.monotonic() >= nextReport and remaining > 60:
                    logger.verbose(f"Still waiting, {formatDuration(remaining)} left")
                    nextReport = time.monotonic() + 300

        except KeyboardInterrupt:
            if not skippable:
                raise

            waited = delay - max(0, deadline - time.monotonic())
            logger.warning(f"Wait skipped after {formatDuration(waited)}, continuing")
            return waited
