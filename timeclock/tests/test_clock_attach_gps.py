"""Tests for attaching verified GPS to an active open public clock-in punch."""

from __future__ import annotations

import json
from unittest.mock import patch

from django.test import Client, TestCase

from timeclock.models import ClockLink, ClockSession
from timeclock.services import make_session_token


class TestAttachClockInGps(TestCase):
    def setUp(self):
        self.client = Client()
        self.link = ClockLink.objects.create(
            token="test-gps-link",
            label="Test Shift Clock",
            timezone="America/New_York",
            is_active=True,
        )

    @patch("timeclock.services.queue_sheet_sync")
    def test_upgrades_denied_open_punch_and_rejects_bad_or_closed_shifts(
        self, mock_sync
    ):
        resp_in = self.client.post(
            f"/api/public/clock/{self.link.token}/in",
            data=json.dumps(
                {
                    "firstName": "Stephanie",
                    "lastName": "Gomez",
                    "email": "stephanie@example.com",
                    "market": "Cleveland Heights",
                    "address": "2456 Lakeside",
                    "gps": None,
                    "gpsStatus": "denied",
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(resp_in.status_code, 201)
        body_in = resp_in.json()
        self.assertEqual(body_in["session"]["clockInGps"], "denied")
        session_token = body_in["sessionToken"]

        # Blocked/missing GPS is rejected cleanly with 400.
        bad = self.client.post(
            f"/api/public/clock/{self.link.token}/gps",
            data=json.dumps(
                {
                    "sessionToken": session_token,
                    "gps": None,
                    "gpsStatus": "denied",
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(bad.json()["error"], "gps_not_ok")

        # Verified GPS upgrades the live punch and marks sheet dirty.
        ok = self.client.post(
            f"/api/public/clock/{self.link.token}/gps",
            data=json.dumps(
                {
                    "sessionToken": session_token,
                    "gps": {"lat": 41.505493, "lng": -81.68129, "accuracy": 14.2},
                    "gpsStatus": "ok",
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.json()["session"]["clockInGps"], "ok")

        row = ClockSession.objects.get(link=self.link, email="stephanie@example.com")
        self.assertEqual(row.clock_in_gps, ClockSession.GPS_OK)
        self.assertAlmostEqual(row.clock_in_lat, 41.505493, places=5)
        self.assertAlmostEqual(row.clock_in_lng, -81.68129, places=5)
        self.assertTrue(row.sheet_dirty)
        self.assertGreaterEqual(mock_sync.call_count, 2)

        # Once clocked out, attaching clock-in GPS returns 409.
        out = self.client.post(
            f"/api/public/clock/{self.link.token}/out",
            data=json.dumps(
                {
                    "sessionToken": make_session_token(row),
                    "gps": {"lat": 41.5055, "lng": -81.6813, "accuracy": 10},
                    "gpsStatus": "ok",
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(out.status_code, 200)

        after_close = self.client.post(
            f"/api/public/clock/{self.link.token}/gps",
            data=json.dumps(
                {
                    "sessionToken": session_token,
                    "gps": {"lat": 41.5055, "lng": -81.6813, "accuracy": 10},
                    "gpsStatus": "ok",
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(after_close.status_code, 409)
        self.assertEqual(after_close.json()["error"], "already_clocked_out")
