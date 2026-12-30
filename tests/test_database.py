from datetime import datetime
import sqlite3
from unittest import TestCase

from database.db import connect, transaction
from database.seed import DEMO_BOOKING_ID, seed


class SeedTests(TestCase):
    def setUp(self):
        self.now = datetime.fromisoformat("2026-12-30T09:00:00+05:30")
        self.db = connect()
        self.addCleanup(self.db.close)
        seed(self.db, self.now, "reviewer")

    def test_seed_counts_and_schedule_are_repeatable(self):
        expected = {
            "service_zones WHERE active = 1": 5,
            "vehicles WHERE supported = 1": 12,
            "charging_units": 10,
            "availability_slots": 350,
            "bookings": 20,
        }
        for table, count in expected.items():
            self.assertEqual(self.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], count)
        copy = connect()
        self.addCleanup(copy.close)
        seed(copy, self.now, "another-reviewer")
        query = "SELECT * FROM availability_slots ORDER BY id"
        self.assertEqual(self.db.execute(query).fetchall(), copy.execute(query).fetchall())
        owner = "SELECT session_id FROM bookings WHERE id = ?"
        self.assertEqual(copy.execute(owner, (DEMO_BOOKING_ID,)).fetchone()[0], "another-reviewer")
        self.assertEqual(self.db.execute(owner, (DEMO_BOOKING_ID,)).fetchone()[0], "reviewer")

    def test_overlapping_unit_reservation_rolls_back(self):
        with self.assertRaisesRegex(sqlite3.IntegrityError, "unit already reserved"), transaction(self.db):
            self.db.execute(
                """INSERT INTO availability_slots VALUES (
                    'overlap', 'U01', 'sector57', '2027-01-01T10:30:00+05:30',
                    '2027-01-01T11:30:00+05:30', 25, 1
                )"""
            )
            self.db.execute(
                """INSERT INTO bookings VALUES (
                    'CO-EXTRA', 'reviewer', 'nexon', '122011', 'overlap', 20,
                    'confirmed', '2026-12-30', '2026-12-30', 'extra'
                )"""
            )
        self.assertIsNone(self.db.execute("SELECT id FROM availability_slots WHERE id='overlap'").fetchone())
