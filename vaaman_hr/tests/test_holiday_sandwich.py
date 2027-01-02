# Copyright (c) 2027, Vaaman and Contributors
# See license.txt
"""Weekly Off / Holiday sandwich policy: delay window and reverse decisions.

Pure decision logic only, so it runs without a site:
	python -m unittest vaaman_hr.tests.test_holiday_sandwich
"""

import unittest
from datetime import date, datetime
from types import SimpleNamespace

from vaaman_hr.holiday_policy import (
	day_is_absent,
	decide_restore,
	find_off_record,
	get_evaluation_window,
	original_status_from_action,
	was_created_by_policy,
)


def rec(name, status, docstatus=1):
	return SimpleNamespace(name=name, status=status, docstatus=docstatus)


class TestSandwichWindow(unittest.TestCase):
	def test_delay_three_days(self):
		start, end = get_evaluation_window("2027-01-20")
		self.assertEqual(end, date(2027, 1, 17))
		self.assertEqual(start, date(2026, 12, 1))

	def test_previous_month_tail_after_month_change(self):
		# On 3 Jan the latest evaluated D is 31 Dec.
		self.assertEqual(get_evaluation_window("2027-01-03"), (date(2026, 12, 1), date(2026, 12, 31)))
		self.assertEqual(get_evaluation_window("2027-01-01"), (date(2026, 12, 1), date(2026, 12, 29)))
		self.assertEqual(get_evaluation_window("2027-01-02"), (date(2026, 12, 1), date(2026, 12, 30)))


class TestDayStatus(unittest.TestCase):
	def test_absent_only_when_all_records_absent(self):
		self.assertTrue(day_is_absent([rec("A", "Absent")]))
		self.assertFalse(day_is_absent([]))
		self.assertFalse(day_is_absent([rec("A", "Absent"), rec("B", "Present")]))
		self.assertFalse(day_is_absent([rec("A", "On Leave")]))

	def test_find_off_record(self):
		self.assertEqual(find_off_record([rec("A", "Weekly Off")]).name, "A")
		self.assertIsNone(find_off_record([rec("A", "Absent")]))

	def test_action_parsing(self):
		self.assertEqual(original_status_from_action("Marked as Absent (Weekly Off Sandwich)"), "Weekly Off")
		self.assertEqual(original_status_from_action("Marked as Absent (Holiday Sandwich)"), "Holiday")
		self.assertIsNone(original_status_from_action("Restored Weekly Off (Sandwich reversed)"))
		self.assertIsNone(original_status_from_action("Marked as Absent (Late Entry)"))


class TestRestoreDecision(unittest.TestCase):
	def test_overwritten_weekly_off_is_reverted_in_place(self):
		att = {"name": "ATT-1", "status": "Absent", "docstatus": 1}
		self.assertEqual(decide_restore(att, [rec("ATT-1", "Absent")], created_by_policy=False), "revert_status")

	def test_policy_created_absent_is_cancelled(self):
		att = {"name": "ATT-2", "status": "Absent", "docstatus": 1}
		self.assertEqual(decide_restore(att, [rec("ATT-2", "Absent")], created_by_policy=True), "cancel")

	def test_no_duplicate_when_real_status_already_exists(self):
		att = {"name": "ATT-3", "status": "Absent", "docstatus": 1}
		day = [rec("ATT-3", "Absent"), rec("ATT-4", "Weekly Off")]
		self.assertEqual(decide_restore(att, day, created_by_policy=True), "cancel_only")
		self.assertEqual(decide_restore(att, day, created_by_policy=False), "cancel_only")

	def test_skip_if_already_restored_or_cancelled(self):
		self.assertEqual(decide_restore({"name": "X", "status": "Weekly Off", "docstatus": 1}, [], False), "skip")
		self.assertEqual(decide_restore({"name": "X", "status": "Absent", "docstatus": 2}, [], True), "skip")
		self.assertEqual(decide_restore(None, [], True), "skip")

	def test_created_by_policy_detection(self):
		log_time = datetime(2026, 12, 21, 23, 2, 3)
		self.assertTrue(was_created_by_policy(datetime(2026, 12, 21, 23, 2, 1), log_time))
		# Saviour WO record created in the morning, overwritten at night
		self.assertFalse(was_created_by_policy(datetime(2026, 12, 21, 9, 40, 50), log_time))
		# Version history proves it was Weekly Off before
		self.assertFalse(was_created_by_policy(datetime(2026, 12, 21, 23, 2, 1), log_time, True))


if __name__ == "__main__":
	unittest.main()
