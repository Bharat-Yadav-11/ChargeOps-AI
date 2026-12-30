CREATE TABLE IF NOT EXISTS service_zones (
    id TEXT PRIMARY KEY,
    label TEXT NOT NULL UNIQUE,
    pincode TEXT NOT NULL UNIQUE CHECK (length(pincode) = 6),
    active INTEGER NOT NULL CHECK (active IN (0, 1))
);

CREATE TABLE IF NOT EXISTS vehicles (
    id TEXT PRIMARY KEY,
    model TEXT NOT NULL UNIQUE,
    supported INTEGER NOT NULL CHECK (supported IN (0, 1))
);

CREATE TABLE IF NOT EXISTS vehicle_aliases (
    alias TEXT PRIMARY KEY,
    vehicle_id TEXT NOT NULL REFERENCES vehicles(id)
);

CREATE TABLE IF NOT EXISTS charging_units (
    id TEXT PRIMARY KEY,
    zone_id TEXT NOT NULL REFERENCES service_zones(id),
    max_kwh INTEGER NOT NULL CHECK (max_kwh BETWEEN 5 AND 40),
    active INTEGER NOT NULL CHECK (active IN (0, 1)),
    UNIQUE (id, zone_id)
);

CREATE TABLE IF NOT EXISTS availability_slots (
    id TEXT PRIMARY KEY,
    unit_id TEXT NOT NULL,
    zone_id TEXT NOT NULL,
    starts_at TEXT NOT NULL,
    ends_at TEXT NOT NULL CHECK (ends_at > starts_at),
    max_kwh INTEGER NOT NULL CHECK (max_kwh BETWEEN 5 AND 40),
    available INTEGER NOT NULL CHECK (available IN (0, 1)),
    UNIQUE (unit_id, starts_at),
    FOREIGN KEY (unit_id, zone_id) REFERENCES charging_units(id, zone_id)
);

CREATE TABLE IF NOT EXISTS bookings (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    vehicle_id TEXT NOT NULL REFERENCES vehicles(id),
    location TEXT NOT NULL REFERENCES service_zones(pincode),
    slot_id TEXT NOT NULL REFERENCES availability_slots(id),
    energy_kwh REAL NOT NULL CHECK (energy_kwh BETWEEN 5 AND 40),
    status TEXT NOT NULL CHECK (status IN ('confirmed', 'completed')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    UNIQUE (session_id, idempotency_key)
);

CREATE UNIQUE INDEX IF NOT EXISTS active_booking_slot
ON bookings (slot_id) WHERE status = 'confirmed';

CREATE INDEX IF NOT EXISTS bookings_owner ON bookings (session_id);

CREATE VIEW IF NOT EXISTS active_reservations AS
SELECT b.id AS booking_id, s.unit_id, s.starts_at, s.ends_at
FROM bookings AS b JOIN availability_slots AS s ON s.id = b.slot_id
WHERE b.status = 'confirmed';

CREATE TRIGGER IF NOT EXISTS prevent_overlapping_booking
BEFORE INSERT ON bookings WHEN NEW.status = 'confirmed'
BEGIN
    SELECT RAISE(ABORT, 'unit already reserved')
    FROM active_reservations AS booked JOIN availability_slots AS requested
        ON requested.id = NEW.slot_id AND requested.unit_id = booked.unit_id
    WHERE booked.starts_at < requested.ends_at AND booked.ends_at > requested.starts_at;
END;

CREATE TRIGGER IF NOT EXISTS prevent_overlapping_reschedule
BEFORE UPDATE OF slot_id, status ON bookings WHEN NEW.status = 'confirmed'
BEGIN
    SELECT RAISE(ABORT, 'unit already reserved')
    FROM active_reservations AS booked JOIN availability_slots AS requested
        ON requested.id = NEW.slot_id AND requested.unit_id = booked.unit_id
    WHERE booked.booking_id <> OLD.id
        AND booked.starts_at < requested.ends_at AND booked.ends_at > requested.starts_at;
END;

CREATE TABLE IF NOT EXISTS escalation_tickets (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    priority TEXT NOT NULL CHECK (priority IN ('normal', 'high', 'urgent')),
    reason TEXT NOT NULL,
    summary TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status = 'open'),
    created_at TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    UNIQUE (session_id, idempotency_key)
);

CREATE TABLE IF NOT EXISTS booking_reschedules (
    session_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    booking_id TEXT NOT NULL REFERENCES bookings(id),
    target_slot TEXT NOT NULL REFERENCES availability_slots(id),
    PRIMARY KEY (session_id, request_id)
);
