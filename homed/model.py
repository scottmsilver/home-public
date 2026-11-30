# homed/model.py
from dataclasses import dataclass

VALID_KINDS = {"toggle", "momentary", "slider", "speed", "readout"}


@dataclass
class Control:
    domain: str
    id: str
    name: str
    kind: str
    on: bool | None = None
    value: float | None = None
    range: tuple | None = None
    options: list | None = None
    mode: str | None = None
    offline: int = 0
    status: str | None = None
    online: bool = True
    # True when `value` is a weather-informed estimate (no live reliable reading).
    estimate: bool = False
    # Epoch seconds a timed hold ends (gate). Carried raw so the browser renders
    # the wall-clock time in the VIEWER's timezone — the server may run in UTC.
    expires_at: int | None = None
    power_revisions: dict[str, str] | None = None
    slider_devices: list[dict] | None = None

    def to_dict(self) -> dict:
        return {
            "domain": self.domain,
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "on": self.on,
            "value": self.value,
            "range": list(self.range) if self.range is not None else None,
            "options": self.options,
            "mode": self.mode,
            "offline": self.offline,
            "status": self.status,
            "online": self.online,
            "estimate": self.estimate,
            "expires_at": self.expires_at,
            **({"power_revisions": self.power_revisions} if self.power_revisions is not None else {}),
            **({"slider_devices": self.slider_devices} if self.slider_devices is not None else {}),
        }
