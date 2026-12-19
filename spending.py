"""Local, speech-only estimate for direct GPT-Live-1.2 calls. Never an account balance."""

from datetime import datetime
import json
import math
from pathlib import Path
from time import monotonic

from local_state import VoiceError, write_json


# Integer units avoid rounding each update to cents. See https://developers.openai.com/api/docs/pricing
USD = 60_000
ACTIVE = 50   # $0.05 per minute
STANDBY = 20  # $0.02 per minute
START = 15 * ACTIVE  # WebRTC initialization counts towards the running duration.
CLOSE_MARGIN = 2 * ACTIVE


def current_month():
    return datetime.now().strftime("%Y-%m")


class SpendLimit(VoiceError):
    pass


class Spending:
    """The popup owns a single session. Only monthly totals survive a restart."""

    def __init__(self, path: Path):
        self.path = path
        self.month = current_month()
        self.total = self.cost = 0
        self.problem = ""
        self.last = None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data["month"], str) or type(data["units"]) is not int or data["units"] < 0:
                raise ValueError
            if data["month"] == self.month:
                self.total = data["units"]
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError):
            self.problem = "Cannot read local API usage. Check usage.json before calling."

    def _month(self):
        month = current_month()
        if self.month != month:
            self.month, self.total = month, 0

    def snapshot(self, settings):
        self._month()
        limit = settings["budget"] * USD
        return dict(call=self.cost / USD, month=self.total / USD,
                    warning=bool(limit and self.total * 100 >= limit * settings["warning"]),
                    blocked=bool(self.problem or self.total + START + CLOSE_MARGIN >= limit), error=self.problem)

    def check_start(self, settings):
        if self.snapshot(settings)["blocked"]:
            raise SpendLimit(self.problem or "Not enough local API budget to start. Check Usage.")

    def start(self):
        """Reserve the minimum on disk before requesting a billable session."""
        self.last = monotonic()
        self.elapsed = self.duration_cost = self.reported = self.cost = 0
        self.paused = False
        try:
            self.update(0)
        except SpendLimit:
            self.total -= self.cost
            self.cost = 0
            raise

    def rejected(self):
        """Only release the reservation if the provider definitively rejected creation."""
        self.total = max(0, self.total - self.cost)  # The month can change during setup.
        self.cost = 0
        self._save()

    def update(self, seconds, paused=False):
        """Integrate observed rates. Server seconds are cumulative and may arrive late or twice."""
        self._month()
        now = monotonic()
        delta = max(0, now - self.last)
        self.last = now
        self.elapsed += delta
        self.duration_cost += delta * (STANDBY if self.paused else ACTIVE)
        self.paused = paused
        if math.isfinite(seconds):
            self.reported = max(self.reported, seconds)
        # If the session began before the local clock started, price unknown time as active.
        estimate = max(START, math.ceil(self.duration_cost + max(0, self.reported - self.elapsed) * ACTIVE))
        if estimate <= self.cost:
            return
        self.total += estimate - self.cost
        self.cost = estimate
        self._save()

    def _save(self):
        try:
            write_json(self.path, {"month": self.month, "units": self.total})
        except OSError:
            self.problem = "Could not save local API usage. Check write access before calling."
            raise SpendLimit(self.problem) from None

    def check_running(self, settings):
        # Leave time for the last update and closing handshake. An organization limit is separate.
        if self.problem or self.total + CLOSE_MARGIN >= settings["budget"] * USD:
            raise SpendLimit(self.problem or "Local API budget reached. Check Usage.")
