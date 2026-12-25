from datetime import date
import unittest

from holiday_calendar import holiday_windows, promotion_schedule


class HolidayCalendarTests(unittest.TestCase):
    def test_federal_holiday_rules_and_easter(self):
        expected = {
            "new-year": (1, 1),
            "mlk": (1, 19),
            "presidents-day": (2, 16),
            "easter": (4, 5),
            "memorial-day": (5, 25),
            "juneteenth": (6, 19),
            "independence-day": (7, 4),
            "labor-day": (9, 7),
            "columbus-day": (10, 12),
            "veterans-day": (11, 11),
            "thanksgiving": (11, 26),
            "black-friday": (11, 27),
            "cyber-monday": (11, 30),
            "christmas": (12, 25),
        }
        days = {window.theme: window.day for window in holiday_windows(2026)}
        for theme, (month, day) in expected.items():
            with self.subTest(theme=theme):
                self.assertEqual(days[theme], date(2026, month, day))
        self.assertEqual(
            next(window.day for window in holiday_windows(2027) if window.theme == "easter"),
            date(2027, 3, 28),
        )

    def test_inclusive_standard_window_and_gap(self):
        before = promotion_schedule(date(2026, 6, 15))
        self.assertIsNone(before["active"])
        self.assertEqual(before["upcoming"]["start"], date(2026, 6, 16))
        for day in (16, 19, 22):
            with self.subTest(day=day):
                event = promotion_schedule(date(2026, 6, day))["active"]
                self.assertEqual(event["theme"], "juneteenth")
                self.assertEqual(event["end"], date(2026, 6, 22))
        self.assertIsNone(promotion_schedule(date(2026, 6, 23))["active"])

    def test_thanksgiving_weekend_handoff(self):
        for day, theme in (
            (26, "thanksgiving"),
            (27, "black-friday"),
            (28, "black-friday"),
            (29, "cyber-monday"),
            (30, "cyber-monday"),
        ):
            with self.subTest(day=day):
                self.assertEqual(promotion_schedule(date(2026, 11, day))["active"]["theme"], theme)
        upcoming = promotion_schedule(date(2026, 11, 27))["upcoming"]
        self.assertEqual(upcoming["start"], date(2026, 11, 29))
        self.assertEqual(upcoming["end"], date(2026, 12, 3))

    def test_extended_christmas_and_new_year_windows(self):
        christmas = promotion_schedule(date(2026, 12, 25))["active"]
        self.assertEqual(christmas["start"], date(2026, 12, 18))
        self.assertEqual(christmas["end"], date(2026, 12, 27))
        expected = {
            "theme": "new-year",
            "day": date(2027, 1, 1),
            "start": date(2026, 12, 28),
            "end": date(2027, 1, 5),
        }
        for today in (date(2026, 12, 28), date(2027, 1, 1), date(2027, 1, 5)):
            with self.subTest(today=today):
                self.assertEqual(promotion_schedule(today)["active"], expected)
        self.assertIsNone(promotion_schedule(date(2027, 1, 6))["active"])


if __name__ == "__main__":
    unittest.main()
