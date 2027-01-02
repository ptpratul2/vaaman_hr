import frappe
from frappe.utils import add_days, cint, get_datetime, getdate, today

# Sandwich rule (unchanged):
#   D-2 = Absent, D-1 = Holiday / Weekly Off, D = Absent  ->  D-1 becomes Absent.
#
# Changes:
#   * Delay: a sandwich is only evaluated once its later Absent day D is at least
#     DELAY_DAYS old (D <= today - DELAY_DAYS), so late Saviour corrections can
#     arrive first. The window starts at the previous month so the tail of the
#     previous month is still evaluated after the delay.
#   * Reverse: when a neighbour of a converted day stops being Absent (Saviour
#     correction, leave, cancellation ...), the day is restored to Weekly Off /
#     Holiday. Done immediately from Attendance doc_events and again as a safety
#     net in the nightly job.

DELAY_DAYS = 0  # no delay (Pratul, 2 Jan 2027); reverse logic handles late corrections
REVERSE_LOOKBACK_DAYS = 35
CREATED_BY_POLICY_SECONDS = 120

OFF_STATUSES = ("Holiday", "Weekly Off")
CONVERSION_PREFIX = "Marked as Absent ("
CONVERSION_SUFFIX = " Sandwich)"
RESTORE_ACTION = "Restored {status} (Sandwich reversed)"

FLAG = "in_sandwich_policy"


# ---------------------------------------------------------------------------
# Pure decision helpers (no DB access, unit-testable)
# ---------------------------------------------------------------------------

def get_evaluation_window(today_date):
	"""Return (start, end) of later-Absent days D that may be evaluated.

	end   = today - DELAY_DAYS
	start = first day of the previous month
	"""
	today_date = getdate(today_date)
	end = add_days(today_date, -DELAY_DAYS)
	first_of_month = today_date.replace(day=1)
	if DELAY_DAYS > 0:
		# with a delay, also cover the previous month's tail
		start = add_days(first_of_month, -1).replace(day=1)
	else:
		# no delay: current month only, D from day 3, as before
		start = add_days(first_of_month, 2)
	return getdate(start), getdate(end)


def iter_days(start, end):
	d = getdate(start)
	end = getdate(end)
	while d <= end:
		yield d
		d = add_days(d, 1)


def day_is_absent(records):
	"""A day counts as Absent only if it has submitted attendance and every
	submitted record on that day is Absent (a duplicate Present/Leave record
	means the employee was not really absent)."""
	if not records:
		return False
	return all(r.status == "Absent" for r in records)


def find_off_record(records):
	"""Return the submitted Holiday / Weekly Off record of the day, if any."""
	for r in records or []:
		if r.status in OFF_STATUSES:
			return r
	return None


def conversion_action(original_status):
	return f"{CONVERSION_PREFIX}{original_status}{CONVERSION_SUFFIX}"


def original_status_from_action(action_taken):
	"""'Marked as Absent (Weekly Off Sandwich)' -> 'Weekly Off'. None if not a conversion."""
	action_taken = (action_taken or "").strip()
	if action_taken.startswith(CONVERSION_PREFIX) and action_taken.endswith(CONVERSION_SUFFIX):
		status = action_taken[len(CONVERSION_PREFIX):-len(CONVERSION_SUFFIX)].strip()
		if status in OFF_STATUSES:
			return status
	return None


def _get(row, key):
	if isinstance(row, dict):
		return row.get(key)
	return getattr(row, key, None)


def decide_restore(policy_att, other_records, created_by_policy):
	"""Decide how to undo one conversion.

	policy_att: dict/None with docstatus and status of the attendance linked in the
	            conversion log.
	other_records: other submitted attendances of the same employee and date.
	created_by_policy: True if the policy inserted the Absent itself (no record
	            existed before, the off day came from the Holiday List).

	Returns one of:
	  "skip"          - nothing to restore (already undone / changed by someone else)
	  "cancel_only"   - another non-Absent attendance already exists for the date
	  "cancel"        - policy created the Absent; original day had no record
	  "revert_status" - policy overwrote an existing Weekly Off / Holiday record
	"""
	if (
		not policy_att
		or cint(_get(policy_att, "docstatus")) != 1
		or _get(policy_att, "status") != "Absent"
	):
		return "skip"

	others = [r for r in other_records or [] if _get(r, "name") != _get(policy_att, "name")]
	if any(_get(r, "status") != "Absent" for r in others):
		# Saviour (or a user) already put a real status on this date.
		# Drop the sandwich Absent so the date is not left with a duplicate.
		return "cancel_only"

	return "cancel" if created_by_policy else "revert_status"


def was_created_by_policy(att_creation, log_creation, has_off_to_absent_version=False):
	"""The policy inserts a fresh Absent only when the day had no record, and
	writes the log right after. An overwritten record was created earlier."""
	if has_off_to_absent_version:
		return False
	if not att_creation or not log_creation:
		return False
	diff = (get_datetime(log_creation) - get_datetime(att_creation)).total_seconds()
	return -5 <= diff <= CREATED_BY_POLICY_SECONDS


# ---------------------------------------------------------------------------
# Data loading
# ---------------------------------------------------------------------------

def _date_key(value):
	return str(getdate(value))


def _load_attendance_map(from_date, to_date, employees=None):
	"""{employee: {date_str: [records]}} of submitted attendance."""
	filters = {
		"attendance_date": ["between", [str(from_date), str(to_date)]],
		"docstatus": 1,
	}
	if employees is not None:
		if not employees:
			return {}
		filters["employee"] = ["in", list(employees)]

	rows = frappe.db.get_all(
		"Attendance",
		filters=filters,
		fields=["name", "employee", "attendance_date", "status", "docstatus", "company", "custom_branch"],
		order_by="creation asc",
	)
	att_map = {}
	for rec in rows:
		att_map.setdefault(rec.employee, {}).setdefault(_date_key(rec.attendance_date), []).append(rec)
	return att_map


class _HolidayListLookup:
	def __init__(self, employee_map, from_date, to_date):
		self.employee_map = employee_map
		self.from_date = from_date
		self.to_date = to_date
		self.default_holiday_lists = {}
		self.list_maps = {}

	def _list_map(self, hl):
		if hl not in self.list_maps:
			rows = frappe.db.get_all(
				"Holiday",
				filters={"parent": hl, "holiday_date": ["between", [str(self.from_date), str(self.to_date)]]},
				fields=["holiday_date", "weekly_off"],
			)
			self.list_maps[hl] = {
				_date_key(r.holiday_date): ("Weekly Off" if r.weekly_off else "Holiday") for r in rows
			}
		return self.list_maps[hl]

	def status(self, emp_name, date):
		emp = self.employee_map.get(emp_name)
		if not emp:
			return None
		hl = emp.holiday_list
		if not hl:
			if emp.company not in self.default_holiday_lists:
				self.default_holiday_lists[emp.company] = frappe.get_cached_value(
					"Company", emp.company, "default_holiday_list"
				)
			hl = self.default_holiday_lists[emp.company]
		if not hl:
			return None
		return self._list_map(hl).get(_date_key(date))


def _get_active_employees():
	employees = frappe.db.get_all(
		"Employee",
		filters={"status": "Active"},
		fields=["name", "user_id", "company", "branch", "holiday_list"],
	)
	return employees, {e.name: e for e in employees}


def _load_conversions(from_date, to_date, employee=None):
	"""Active sandwich conversions: conversion logs whose linked attendance is
	still submitted and Absent. Returns list of dicts with parsed date."""
	filters = {
		"action_taken": ["like", f"{CONVERSION_PREFIX}%{CONVERSION_SUFFIX}"],
		"attendance": ["is", "set"],
	}
	if employee:
		filters["employee"] = employee
	logs = frappe.db.get_all(
		"Attendance Policy Log",
		filters=filters,
		fields=["name", "employee", "attendance", "attendance_date", "action_taken", "creation"],
		order_by="creation asc",
	)
	logs = [l for l in logs if original_status_from_action(l.action_taken) and l.employee and l.attendance_date]
	logs = [l for l in logs if getdate(from_date) <= getdate(l.attendance_date) <= getdate(to_date)]
	if not logs:
		return []

	att_names = list({l.attendance for l in logs})
	atts = {
		a.name: a
		for a in frappe.db.get_all(
			"Attendance",
			filters={"name": ["in", att_names]},
			fields=["name", "employee", "attendance_date", "status", "docstatus", "creation"],
		)
	}

	# latest conversion log per attendance
	latest = {}
	for l in logs:
		att = atts.get(l.attendance)
		if not att or cint(att.docstatus) != 1 or att.status != "Absent":
			continue
		if att.employee != l.employee:
			continue
		latest[l.attendance] = frappe._dict(
			log=l.name,
			log_creation=l.creation,
			employee=l.employee,
			attendance=l.attendance,
			date=getdate(l.attendance_date),
			original_status=original_status_from_action(l.action_taken),
			att_creation=att.creation,
		)
	return list(latest.values())


def _has_off_to_absent_version(attendance):
	try:
		versions = frappe.db.get_all(
			"Version",
			filters={"ref_doctype": "Attendance", "docname": attendance},
			fields=["data"],
		)
	except Exception:
		return False
	for v in versions:
		try:
			data = frappe.parse_json(v.data or "{}")
		except Exception:
			continue
		for change in data.get("changed") or []:
			if len(change) >= 3 and change[0] == "status" and change[1] in OFF_STATUSES and change[2] == "Absent":
				return True
	return False


# ---------------------------------------------------------------------------
# Restore
# ---------------------------------------------------------------------------

def _write_log(employee, attendance, date, action, remarks):
	frappe.get_doc({
		"doctype": "Attendance Policy Log",
		"employee": employee,
		"attendance": attendance,
		"attendance_date": str(date),
		"action_taken": action,
		"remarks": remarks,
	}).insert(ignore_permissions=True)


def restore_conversion(conv, day_records, reason=""):
	"""Restore one converted day if its sandwich basis no longer holds.
	day_records: submitted attendances of conv.employee on conv.date.
	Returns the action performed, or None."""
	policy_att = next((r for r in day_records if r.name == conv.attendance), None)
	if not policy_att:
		return None

	created = was_created_by_policy(
		conv.att_creation, conv.log_creation, _has_off_to_absent_version(conv.attendance)
	)
	action = decide_restore(policy_att, day_records, created)
	if action == "skip":
		return None

	status = conv.original_status
	prev_flag = frappe.flags.get(FLAG)
	frappe.flags[FLAG] = True
	try:
		if action in ("cancel", "cancel_only"):
			doc = frappe.get_doc("Attendance", conv.attendance)
			doc.flags.ignore_permissions = True
			doc.cancel()
			# Attendance.on_cancel deletes policy logs linked to the cancelled
			# attendance, so write the restore log after cancelling.
			_write_log(
				conv.employee, conv.attendance, conv.date,
				RESTORE_ACTION.format(status=status),
				f"Sandwich Absent {conv.attendance} on {conv.date} cancelled — "
				f"{'the day had no attendance record before the sandwich policy' if action == 'cancel' else 'another attendance already exists for this date'}"
				f"{reason}.",
			)
		elif action == "revert_status":
			frappe.db.set_value("Attendance", conv.attendance, "status", status)
			_write_log(
				conv.employee, conv.attendance, conv.date,
				RESTORE_ACTION.format(status=status),
				f"{conv.attendance} on {conv.date} restored from Absent to {status} — "
				f"sandwich condition no longer holds{reason}.",
			)
		frappe.db.commit()
	finally:
		frappe.flags[FLAG] = prev_flag
	return action


def _basis_holds(emp_days, date):
	prev_day = emp_days.get(_date_key(add_days(date, -1)), [])
	next_day = emp_days.get(_date_key(add_days(date, 1)), [])
	return day_is_absent(prev_day) and day_is_absent(next_day)


def reverse_stale_conversions(from_date, to_date, employee=None, dry_run=False):
	"""Restore conversions (days between from_date and to_date) whose neighbours
	are no longer both submitted Absent. Returns list of results."""
	conversions = _load_conversions(from_date, to_date, employee=employee)
	if not conversions:
		return []

	employees = list({c.employee for c in conversions})
	load_from = add_days(getdate(from_date), -1)
	load_to = add_days(getdate(to_date), 1)
	att_map = _load_attendance_map(load_from, load_to, employees=employees)

	results = []
	for conv in conversions:
		emp_days = att_map.get(conv.employee, {})
		if _basis_holds(emp_days, conv.date):
			continue
		day_records = emp_days.get(_date_key(conv.date), [])
		if dry_run:
			policy_att = next((r for r in day_records if r.name == conv.attendance), None)
			created = was_created_by_policy(
				conv.att_creation, conv.log_creation, _has_off_to_absent_version(conv.attendance)
			)
			action = decide_restore(policy_att, day_records, created) if policy_att else "skip"
			results.append((conv, action))
			continue
		try:
			action = restore_conversion(conv, day_records)
			if action and action != "skip":
				results.append((conv, action))
				# refresh this employee's day in the map
				emp_days[_date_key(conv.date)] = [
					r for r in day_records if not (r.name == conv.attendance and action in ("cancel", "cancel_only"))
				]
				for r in emp_days[_date_key(conv.date)]:
					if r.name == conv.attendance:
						r.status = conv.original_status
		except Exception:
			frappe.db.rollback()
			frappe.log_error(
				frappe.get_traceback(),
				f"Holiday Sandwich Reverse — {conv.employee} on {conv.date}",
			)
	return results


def _check_neighbours_of(employee, x_date):
	"""An attendance of the employee on x_date changed. If x_date-1 or x_date+1 is a
	converted sandwich day whose basis no longer holds, restore it."""
	x_date = getdate(x_date)
	reverse_stale_conversions(add_days(x_date, -1), add_days(x_date, 1), employee=employee)


def _schedule_neighbour_check(doc):
	if frappe.flags.get(FLAG):
		return
	employee, x_date = doc.employee, doc.attendance_date
	if not employee or not x_date:
		return

	def _run():
		try:
			_check_neighbours_of(employee, x_date)
		except Exception:
			frappe.log_error(frappe.get_traceback(), "Holiday Sandwich Reverse (doc event)")

	# Run after commit so that a cancel+recreate done by a sync (e.g. Saviour)
	# is complete before the neighbours are judged.
	if hasattr(frappe.db, "after_commit"):
		frappe.db.after_commit.add(_run)
	else:
		_run()


def on_attendance_submit(doc, method=None):
	"""Attendance submitted with a non-Absent status: a neighbour may need restore."""
	if doc.status == "Absent":
		return
	_schedule_neighbour_check(doc)


def on_attendance_cancel(doc, method=None):
	"""An Absent attendance was cancelled: a neighbour may need restore."""
	if doc.status != "Absent":
		return
	_schedule_neighbour_check(doc)


def on_attendance_update_after_submit(doc, method=None):
	before = doc.get_doc_before_save() if hasattr(doc, "get_doc_before_save") else None
	if before and before.status == doc.status:
		return
	if doc.status == "Absent" and not (before and before.status != "Absent"):
		return
	_schedule_neighbour_check(doc)


# ---------------------------------------------------------------------------
# Nightly job
# ---------------------------------------------------------------------------

def process_holiday_sandwich_policy():
	"""
	Runs daily at 11 PM via scheduler (0 23 * * *).

	1. Reverse pass: restore sandwich-converted days (last REVERSE_LOOKBACK_DAYS)
	   whose day before / day after is no longer Absent.
	2. Conversion pass: for every active employee, every later-Absent day D from
	   the 1st of the previous month up to today - DELAY_DAYS:
		D-2 = Absent
		D-1 = Holiday or Weekly Off   ← replaced with Absent
		D   = Absent
	"""
	frappe.set_user("Administrator")
	prev_flag = frappe.flags.get(FLAG)
	frappe.flags[FLAG] = True
	try:
		today_date = getdate(today())

		reverse_from = add_days(today_date, -REVERSE_LOOKBACK_DAYS)
		reverse_stale_conversions(reverse_from, today_date)

		start_d, end_d = get_evaluation_window(today_date)
		if end_d < start_d:
			return

		employees, employee_map = _get_active_employees()
		if not employees:
			return

		load_from = add_days(start_d, -2)
		att_map = _load_attendance_map(load_from, today_date, employees=list(employee_map))
		holidays = _HolidayListLookup(employee_map, load_from, end_d)

		for emp_name, employee in employee_map.items():
			emp_days = att_map.setdefault(emp_name, {})

			for d in iter_days(start_d, end_d):
				d1 = add_days(d, -1)
				d2 = add_days(d, -2)
				recs_d = emp_days.get(_date_key(d), [])
				recs_d1 = emp_days.get(_date_key(d1), [])
				recs_d2 = emp_days.get(_date_key(d2), [])

				if not day_is_absent(recs_d) or not day_is_absent(recs_d2):
					continue

				off_rec = find_off_record(recs_d1)
				if off_rec:
					original_status = off_rec.status
				elif not recs_d1:
					original_status = holidays.status(emp_name, d1)
					if not original_status:
						continue
				else:
					# already Absent (e.g. converted earlier) or some other status
					continue

				holiday_date = d1
				try:
					if off_rec:
						# Existing Weekly Off / Holiday record: overwrite status in place
						frappe.db.set_value("Attendance", off_rec.name, "status", "Absent")
						frappe.db.commit()
						att_name = off_rec.name
					else:
						att = frappe.new_doc("Attendance")
						att.employee = emp_name
						att.attendance_date = holiday_date
						att.status = "Absent"
						att.company = employee.company
						att.custom_branch = employee.branch
						att.flags.ignore_permissions = True
						att.insert()
						att.submit()
						frappe.db.commit()
						att_name = att.name

					_write_log(
						emp_name, att_name, holiday_date,
						conversion_action(original_status),
						f"{original_status} on {holiday_date} marked as Absent — "
						f"employee was absent on {d2} (day before) "
						f"and {d} (day after).",
					)
					frappe.db.commit()

					emp_days[_date_key(d1)] = [frappe._dict({
						"name": att_name,
						"employee": emp_name,
						"attendance_date": holiday_date,
						"status": "Absent",
						"company": (off_rec.company if off_rec else None) or employee.company,
						"custom_branch": (off_rec.custom_branch if off_rec else None) or employee.branch,
					})]
				except Exception:
					frappe.log_error(
						frappe.get_traceback(),
						f"Holiday Sandwich Policy — {emp_name} on {holiday_date}",
					)
	finally:
		frappe.flags[FLAG] = prev_flag


def debug_holiday_sandwich():
	"""
	Read-only debug — prints what the sandwich policy will convert and restore.
	Usage: bench --site [site] execute vaaman_hr.holiday_policy.debug_holiday_sandwich
	"""
	today_date = getdate(today())
	start_d, end_d = get_evaluation_window(today_date)
	print(
		f"\n=== Holiday Sandwich Debug — today {today_date}, evaluating later-Absent day D "
		f"from {start_d} to {end_d} (D <= today - {DELAY_DAYS}) ===\n"
	)

	print(f"--- Reverse candidates (last {REVERSE_LOOKBACK_DAYS} days) ---")
	restores = reverse_stale_conversions(add_days(today_date, -REVERSE_LOOKBACK_DAYS), today_date, dry_run=True)
	for conv, action in restores:
		print(f"Employee {conv.employee} | {conv.date} {conv.original_status} | {conv.attendance} >>> RESTORE ({action}) <<<")
	print(f"Total to restore: {len(restores)}\n")

	if end_d < start_d:
		print("Nothing to evaluate for conversion.")
		return

	employees, employee_map = _get_active_employees()
	print(f"Total active employees: {len(employees)}\n")
	load_from = add_days(start_d, -2)
	att_map = _load_attendance_map(load_from, today_date, employees=list(employee_map))
	holidays = _HolidayListLookup(employee_map, load_from, end_d)

	matched = 0
	for emp_name in employee_map:
		emp_days = att_map.get(emp_name, {})
		for d in iter_days(start_d, end_d):
			d1 = add_days(d, -1)
			d2 = add_days(d, -2)
			if not day_is_absent(emp_days.get(_date_key(d), [])) or not day_is_absent(emp_days.get(_date_key(d2), [])):
				continue
			recs_d1 = emp_days.get(_date_key(d1), [])
			off_rec = find_off_record(recs_d1)
			if off_rec:
				d1_status, source = off_rec.status, "Attendance record"
			elif not recs_d1:
				d1_status = holidays.status(emp_name, d1)
				if not d1_status:
					continue
				source = "Holiday List"
			else:
				continue
			print(
				f"Employee {emp_name} | {d2} Absent → {d1} {d1_status} ({source}) → {d} Absent"
				f"  >>> WILL BE MARKED ABSENT <<<"
			)
			matched += 1

	print(f"\n=== Total sandwiches found: {matched} ===")
