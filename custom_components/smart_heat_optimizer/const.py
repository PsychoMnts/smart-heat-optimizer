"""Shared configuration and defaults."""

DOMAIN = "smart_heat_optimizer"
MAX_ZONES = 4
SLOT_SECONDS = 900
DEFAULTS = {
    "simulation": True,
    "cheap_price": 0.18,
    "high_price": 0.32,
    "extreme_price": 0.65,
    "min_change_minutes": 30,
    "override_minutes": 120,
    "retention_days": 90,
    "training_days": 30,
    "shared_meter": False,
    "aux_in_total": False,
    "priority_overrides": False,
    "thermal_kw": 8.0,
    "cop_at_7": 4.0,
    "cop_slope": 0.08,
    "aux_below": -5.0,
    "cold_capacity_fraction": 0.65,
    "export_price": 0.0,
    "price_multiplier": 1.0,
    "price_offset": 0.0,
}
ZONE_DEFAULTS = {
    "comfort": 21.0,
    "lower": 20.0,
    "upper": 22.0,
    "safety": 16.0,
    "emitter": "floor",
    "weight": 1.0,
    "open_loop": False,
}
