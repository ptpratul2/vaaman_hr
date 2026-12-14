"""Runtime toggle for Head Office attendance auto-status (no bench migrate).

Stores a Check on the Single doctype Vaaman Settings via Custom Field + tabSingles.
That does not ALTER business tables, so it is safe on a live site.
"""

import frappe
from frappe.utils import cint

SETTINGS_DOCTYPE = "Vaaman Settings"
FIELDNAME = "enable_head_office_attendance_policy"
SECTION_FIELDNAME = "head_office_attendance_section"


def _singles_value():
	val = frappe.db.sql(
		"""
		SELECT `value` FROM `tabSingles`
		WHERE `doctype` = %s AND `field` = %s
		LIMIT 1
		""",
		(SETTINGS_DOCTYPE, FIELDNAME),
	)
	return val[0][0] if val else None


def is_head_office_attendance_policy_enabled():
	"""True unless explicitly disabled. Missing setting keeps current live behaviour."""
	val = _singles_value()
	if val is None:
		return True
	return cint(val) == 1


def ensure_toggle_field(doc=None, method=None):
	"""Create Custom Fields on Vaaman Settings if missing. Safe to call repeatedly."""
	created = False

	if not frappe.db.exists("Custom Field", {"dt": SETTINGS_DOCTYPE, "fieldname": SECTION_FIELDNAME}):
		if not frappe.get_meta(SETTINGS_DOCTYPE).has_field(SECTION_FIELDNAME):
			frappe.get_doc(
				{
					"doctype": "Custom Field",
					"dt": SETTINGS_DOCTYPE,
					"fieldname": SECTION_FIELDNAME,
					"label": "Head Office Attendance Policy",
					"fieldtype": "Section Break",
					"insert_after": "enable_auto_payment_request",
				}
			).insert(ignore_permissions=True)
			created = True

	if not frappe.db.exists("Custom Field", {"dt": SETTINGS_DOCTYPE, "fieldname": FIELDNAME}):
		if not frappe.get_meta(SETTINGS_DOCTYPE).has_field(FIELDNAME):
			frappe.get_doc(
				{
					"doctype": "Custom Field",
					"dt": SETTINGS_DOCTYPE,
					"fieldname": FIELDNAME,
					"label": "Enable Head Office Attendance Auto Status",
					"fieldtype": "Check",
					"insert_after": SECTION_FIELDNAME,
					"default": "1",
					"description": (
						"When enabled, Head Office policy auto-updates Attendance status and "
						"Status for Other Half (half_day_status) from checkins. "
						"Disable while HR amends attendance so Present is not overwritten to Absent."
					),
				}
			).insert(ignore_permissions=True)
			created = True

	if _singles_value() is None:
		frappe.db.sql(
			"""
			INSERT INTO `tabSingles` (`doctype`, `field`, `value`)
			VALUES (%s, %s, %s)
			""",
			(SETTINGS_DOCTYPE, FIELDNAME, "1"),
		)
		created = True

	if created:
		frappe.clear_cache(doctype=SETTINGS_DOCTYPE)

	return {"enabled": is_head_office_attendance_policy_enabled(), "created": created}


@frappe.whitelist()
def get_ho_policy_toggle():
	ensure_toggle_field()
	return {"enabled": is_head_office_attendance_policy_enabled()}


@frappe.whitelist()
def set_ho_policy_toggle(enable):
	if not frappe.has_permission(SETTINGS_DOCTYPE, "write"):
		frappe.throw("Not permitted to update Vaaman Settings", frappe.PermissionError)

	ensure_toggle_field()
	enabled = "1" if cint(enable) else "0"

	if _singles_value() is None:
		frappe.db.sql(
			"""
			INSERT INTO `tabSingles` (`doctype`, `field`, `value`)
			VALUES (%s, %s, %s)
			""",
			(SETTINGS_DOCTYPE, FIELDNAME, enabled),
		)
	else:
		frappe.db.sql(
			"""
			UPDATE `tabSingles`
			SET `value` = %s
			WHERE `doctype` = %s AND `field` = %s
			""",
			(enabled, SETTINGS_DOCTYPE, FIELDNAME),
		)

	frappe.clear_cache(doctype=SETTINGS_DOCTYPE)
	if hasattr(frappe.db, "value_cache") and SETTINGS_DOCTYPE in frappe.db.value_cache:
		frappe.db.value_cache[SETTINGS_DOCTYPE].pop(FIELDNAME, None)

	return {"enabled": enabled == "1"}
