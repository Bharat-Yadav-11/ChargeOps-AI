from datetime import datetime, time, timedelta
import sqlite3

from database.db import initialize, transaction

ZONES = (
    ("sector57", "Demo Sector 57 parking zone", "122011"),
    ("greens", "Demo Greens parking zone", "122018"),
    ("ridge", "Demo Ridge parking zone", "110070"),
    ("lake", "Demo Lake parking zone", "201301"),
    ("orchard", "Demo Orchard parking zone", "122101"),
)
VEHICLES = (
    ("nexon", "Tata Nexon EV", ("Nexon", "Nexon EV")),
    ("tiago", "Tata Tiago EV", ("Tiago", "Tiago EV")),
    ("tigor", "Tata Tigor EV", ("Tigor", "Tigor EV")),
    ("punch", "Tata Punch EV", ("Punch", "Punch EV")),
    ("curvv", "Tata Curvv EV", ("Curvv", "Curvv EV")),
    ("zs", "MG ZS EV", ("ZS EV",)),
    ("comet", "MG Comet EV", ("Comet", "Comet EV")),
    ("windsor", "MG Windsor EV", ("Windsor", "Windsor EV")),
    ("kona", "Hyundai Kona Electric", ("Kona", "Kona EV")),
    ("ioniq5", "Hyundai Ioniq 5", ("Ioniq 5",)),
    ("atto3", "BYD Atto 3", ("Atto 3",)),
    ("ev6", "Kia EV6", ("EV6",)),
    ("leaf", "Nissan Leaf", ("Leaf",)),
)
HOURS = (10, 12, 16, 18, 19)
DEMO_BOOKING_ID = "CO-DEMO-001"
UNSUPPORTED_PIN = "110001"


def slot_id(unit_id: str, starts_at: datetime) -> str:
    return f"{unit_id}-{starts_at:%Y%m%d-%H%M}"


def seed(db: sqlite3.Connection, now: datetime, session_id: str) -> None:
    if now.utcoffset() != timedelta(hours=5, minutes=30):
        raise ValueError("Seed clock must use India time")
    initialize(db)
    units = [
        (f"U{index * 2 + offset + 1:02}", zone, capacity, 1)
        for index, (zone, _, _) in enumerate(ZONES)
        for offset, capacity in enumerate((25, 40))
    ]
    slots = {}
    for unit, zone, maximum, _ in units:
        for day in range(7):
            for hour in HOURS:
                starts = datetime.combine(now.date() + timedelta(days=day), time(hour), now.tzinfo)
                ends = starts + timedelta(hours=1)
                available = not (zone == "sector57" and day == 1 and hour == 18)
                slots[unit, day, hour] = (
                    slot_id(unit, starts), unit, zone, starts.isoformat(), ends.isoformat(),
                    maximum, int(available),
                )
    created = (now - timedelta(days=1)).isoformat()
    demo_slot = slots["U01", 2, 10][0]
    bookings = [
        (DEMO_BOOKING_ID, session_id, "nexon", ZONES[0][2], demo_slot, 20, "confirmed",
         created, created, "seed-demo")
    ]
    # Background reservations include a predictable sold-out window in Demo Greens.
    reserved = [("U03", 1, 18), ("U04", 1, 18)]
    reserved += [(unit, day, 10) for day in (3, 4) for unit, *_ in units][:17]
    pin_by_zone = {zone: pin for zone, _, pin in ZONES}
    for index, (unit, day, hour) in enumerate(reserved, 1):
        slot, _, zone, *_ = slots[unit, day, hour]
        bookings.append((
            f"CO-SEED-{index:03}", "demo-background", "nexon", pin_by_zone[zone], slot,
            20, "confirmed", created, created, f"seed-{index}",
        ))

    with transaction(db):
        db.executemany("INSERT INTO service_zones VALUES (?, ?, ?, ?)",
                       [(*zone, 1) for zone in ZONES] +
                       [("outside", "Demo out-of-area zone", UNSUPPORTED_PIN, 0)])
        db.executemany("INSERT INTO vehicles VALUES (?, ?, ?)",
                       [(key, name, int(key != "leaf")) for key, name, _ in VEHICLES])
        db.executemany("INSERT INTO vehicle_aliases VALUES (?, ?)",
                       [(alias.casefold(), key) for key, name, aliases in VEHICLES
                        for alias in (name, *aliases)])
        db.executemany("INSERT INTO charging_units VALUES (?, ?, ?, ?)", units)
        db.executemany("INSERT INTO availability_slots VALUES (?, ?, ?, ?, ?, ?, ?)", slots.values())
        db.executemany("INSERT INTO bookings VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", bookings)
