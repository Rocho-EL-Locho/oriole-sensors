"""Ambient light like Android's AutomaticBrightnessController: when the relevant ambient brightness changes.

Values from the Pixel 6 stock image (CP3A.261005.002.A1): the framework-res overlay (config_ambient…,
config_autoBrightness…) and /vendor/etc/displayconfig. Lux values are weighted over 5 s (slow) and 50 ms (fast); a new
value only counts once both cross a threshold and stay there long enough. Times are in seconds.
"""
LEVELS = (2, 3, 4, 5, 6, 7, 8, 9, 10, 20, 30, 40, 50, 60, 70, 80, 90, 100, 200, 300, 400, 500, 1000, 2000, 3000, 4000)
BRIGHTENING = (5186, 4333, 3666, 2999, 2759, 2519, 2279, 2039, 1799, 799, 527, 499, 470, 517, 565, 612, 660, 708, 742,
               636, 582, 549, 369, 294, 269, 220, 220)     # per mille above the current value, per level
DARKENING = (525, 683, 666, 650, 640, 630, 620, 610, 600, 500, 500, 440, 385, 382, 379, 376, 373, 371, 367, 387, 397, 403,
             380, 345, 333, 283, 283)                      # per mille below
BRIGHTENING_MIN, DARKENING_MIN = 10.0, 2.0  # lux, displayconfig ambientBrightnessChangeThresholds
DEBOUNCE_BRIGHTEN, DEBOUNCE_DARKEN = 1.0, 4.0   # config_autoBrightness…LightDebounce
HORIZON_LONG, HORIZON_SHORT = 5.0, 0.05     # ambientLightHorizonLong/Short
PREDICTION = 0.1                            # AMBIENT_LIGHT_PREDICTION_TIME_MILLIS
RATE = 0.25                                 # config_autoBrightnessLightSensorRate

# brightness curve: config_autoBrightnessLevels (with 0 in front) and config_autoBrightnessDisplayValuesNits
LUX = (0, 1, 2, 3, 4, 8, 12, 20, 33, 55, 90, 148, 245, 403, 665, 1097, 1808, 2981, 5000, 10000, 20000)
NITS = (5.139054775, 9.962018967, 18.34823036, 21.55068207, 24.01677895, 30.62162209, 35.09486389, 41.22496414,
        47.67607117, 55.73002243, 66.24126434, 79.67613983, 98.04727173, 125.1222, 161.6875153, 208.4885559, 264.8221436,
        327.8974304, 401.1676636, 750.0, 900.0)
# sunlight mode (HBM): displayconfig highBrightnessMode minimumLux; panel levels 2048…4095 = 550…800 nits
# (s6e3fc3_brightness_capability). The panel driver enforces the time limit and 90 Hz.
SUNLIGHT_MIN_LUX = 10000.0
SUNLIGHT_NITS, SUNLIGHT_LEVELS = (550.0, 800.0), (2048, 4095)


def thresholds(lux):
    """(brighter from, darker from) for the current value, like HysteresisLevels."""
    i = sum(lux >= s for s in LEVELS)
    return (max(lux * (1 + BRIGHTENING[i] / 1000), lux + BRIGHTENING_MIN),
            max(min(lux * (1 - DARKENING[i] / 1000), lux - DARKENING_MIN), 0.0))


def sunlight_level(lux):
    """Panel level in sunlight mode, or 0 if it is not bright enough for it."""
    if lux is None or lux < SUNLIGHT_MIN_LUX:
        return 0
    i = min(max(k for k, x in enumerate(LUX) if x <= lux), len(LUX) - 2)
    nits = NITS[i] + (NITS[i + 1] - NITS[i]) * (lux - LUX[i]) / (LUX[i + 1] - LUX[i])
    nits = min(max(nits, SUNLIGHT_NITS[0]), SUNLIGHT_NITS[1])
    a, b = SUNLIGHT_LEVELS
    return round(a + (nits - SUNLIGHT_NITS[0]) / (SUNLIGHT_NITS[1] - SUNLIGHT_NITS[0]) * (b - a))


class AmbientLight:
    """lead: a pending change already shows in `reported` this much earlier – for receivers that wait that long
    themselves and then take the current value (KWin: 2 s). If the change does not happen, the old value is back."""

    def __init__(self, lead=0.0):
        self.lead = lead
        self.samples = []           # [[time, lux]], oldest first
        self.lux = None             # current value (Android's mAmbientLux)
        self.brighter = self.darker = None
        self.reported = None

    def sample(self, t, lux):
        self.samples.append([t, lux])
        return self.check(t)

    def _trim(self, since):
        # The sensor only reports changes: the newest old sample is valid until the next one, so it is kept.
        while len(self.samples) > 1 and self.samples[1][0] <= since:
            self.samples.pop(0)
        if self.samples and self.samples[0][0] < since:
            self.samples[0][0] = since

    def average(self, t, span):
        """Weighted average; the weight rises linearly from 0 (5 s ago) to now."""
        def integral(x):
            return x * (x * 0.5 + HORIZON_LONG)
        start = t - span
        first = 0
        while first < len(self.samples) - 1 and self.samples[first + 1][0] <= start:
            first += 1
        total = weight = 0.0
        end = PREDICTION
        for when, lux in reversed(self.samples[first:]):
            begin = max(when, start) - t
            g = integral(end) - integral(begin)
            total, weight, end = total + g * lux, weight + g, begin
        return total / weight

    def _since(self, t, beyond):
        """Since when have all samples been beyond the threshold without a break?"""
        for when, lux in reversed(self.samples):
            if not beyond(lux):
                break
            t = when
        return t

    def check(self, t):
        """Advance the controller; returns the time until the next necessary check, or None."""
        if not self.samples:
            return None
        self._trim(t - HORIZON_LONG)
        if self.lux is None:        # the first value after switching on counts at once
            self._set(self.average(t, HORIZON_SHORT))
        slow, fast = self.average(t, HORIZON_LONG), self.average(t, HORIZON_SHORT)
        if slow >= self.brighter and fast >= self.brighter:
            due = self._since(t, lambda x: x > self.brighter) + DEBOUNCE_BRIGHTEN
        elif slow <= self.darker and fast <= self.darker:
            due = self._since(t, lambda x: x < self.darker) + DEBOUNCE_DARKEN
        else:
            due = None
        if due is not None and due <= t:
            self._set(fast)
            due = None
        self.reported = fast if due is not None and due - t <= self.lead else self.lux
        last = self.samples[-1][1]
        # without a new sample something can only happen while the last one is beyond a threshold
        return RATE if not self.darker < last < self.brighter else None

    def _set(self, lux):
        self.lux = lux
        self.brighter, self.darker = thresholds(lux)
