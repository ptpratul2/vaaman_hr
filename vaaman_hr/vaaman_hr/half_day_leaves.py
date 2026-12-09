import frappe
from frappe.utils import add_days, flt, getdate, today

from vaaman_hr.vaaman_hr.head_office_policy import (
    compute_head_office_status,
    get_checkin_logs,
    get_policy_punch_times,
    is_head_office_employee,
)

# Re-apply only for recent days so historical attendance is not rewritten
# when late checkins / sync catch up for old dates.
REAPPLY_LOOKBACK_DAYS = 7
MANUAL_ATTENDANCE_ACTION = "Manual attendance"


def _is_attendance_form_save():
    """True when this request is saving the Attendance form itself.

    Checkin sync, leave, and the scheduler also insert Attendance, but their
    request document is not Attendance.
    """
    if frappe.flags.get("in_head_office_attendance_policy"):
        return False
    form = getattr(frappe.local, "form_dict", None) or {}
    if form.get("action") == "Cancel":
        return False
    cmd = str(form.get("cmd") or "")
    if cmd not in (
        "frappe.desk.form.save.savedocs",
        "frappe.client.save",
        "frappe.client.submit",
        "frappe.client.insert",
    ):
        return False
    raw = form.get("doc")
    if isinstance(raw, dict):
        return raw.get("doctype") == "Attendance"
    if raw:
        return '"doctype":"Attendance"' in str(raw).replace(" ", "")
    return form.get("doctype") == "Attendance"


def mark_manual_attendance_from_form(doc):
    """Remember a Head Office form save on this document for the rest of the request."""
    if not doc or not getattr(doc, "employee", None):
        return
    if not _is_attendance_form_save():
        return
    if not is_head_office_employee(doc.employee):
        return
    doc.flags.vaaman_manual_attendance = True


def _ensure_manual_attendance_log(doc):
    """Store the form-save lock where a later checkin can see it. No new Attendance column."""
    if not doc or not doc.get("name") or not doc.flags.get("vaaman_manual_attendance"):
        return
    if frappe.db.exists(
        "Attendance Policy Log",
        {"attendance": doc.name, "action_taken": MANUAL_ATTENDANCE_ACTION},
    ):
        return
    frappe.get_doc(
        {
            "doctype": "Attendance Policy Log",
            "employee": doc.employee,
            "attendance": doc.name,
            "attendance_date": str(doc.attendance_date),
            "action_taken": MANUAL_ATTENDANCE_ACTION,
            "remarks": "Saved from the Attendance form. Head Office hours policy will not change this record.",
        }
    ).insert(ignore_permissions=True)


def _is_manual_attendance(doc):
    if not doc or not doc.get("name"):
        return False
    flags = getattr(doc, "flags", None)
    if flags and flags.get("vaaman_manual_attendance"):
        return True
    return bool(
        frappe.db.exists(
            "Attendance Policy Log",
            {"attendance": doc.name, "action_taken": MANUAL_ATTENDANCE_ACTION},
        )
    )


def is_protected_from_shift_auto_attendance(attendance):
    """Head Office leave, attendance request, amend, and manual attendance stay as saved.

    Shift Type Mark Attendance writes the other half with db.set_value, so the
    hours-policy skip never runs. Call this before that write.
    """
    if not attendance:
        return False
    if isinstance(attendance, str):
        attendance = frappe.db.get_value(
            "Attendance",
            attendance,
            ["name", "employee", "attendance_request", "leave_application", "amended_from"],
            as_dict=True,
        )
    if not attendance or not attendance.get("employee"):
        return False
    if not is_head_office_employee(attendance.get("employee")):
        return False
    if (
        attendance.get("amended_from")
        or attendance.get("attendance_request")
        or attendance.get("leave_application")
    ):
        return True
    return _is_manual_attendance(attendance)

def apply_attendance_status(doc, working_hours, status, half_day_status, logs, late_entry=0, early_exit=0):
    in_dt, out_dt = get_policy_punch_times(logs) if logs else (None, None)

    values = {
        "working_hours": flt(working_hours),
        "status": status,
        "half_day_status": half_day_status or "",
        "late_entry": late_entry,
        "early_exit": early_exit,
    }
    if in_dt:
        values["in_time"] = in_dt
    if out_dt:
        values["out_time"] = out_dt

    # Skip write if nothing changed (avoids noisy updates / recursive hooks)
    changed = False
    for field, value in values.items():
        current = doc.get(field)
        if field in ("working_hours",):
            if flt(current) != flt(value):
                changed = True
                break
        elif str(current or "") != str(value or ""):
            changed = True
            break
    if not changed:
        return

    frappe.db.set_value("Attendance", doc.name, values, update_modified=False)
    doc.working_hours = flt(working_hours)
    doc.status = status
    doc.half_day_status = half_day_status or ""
    doc.late_entry = late_entry
    doc.early_exit = early_exit


def _within_reapply_window(attendance_date):
    """True for today and the last REAPPLY_LOOKBACK_DAYS — not older history."""
    return getdate(attendance_date) >= getdate(add_days(today(), -REAPPLY_LOOKBACK_DAYS))


def apply_head_office_policy_to_attendance(doc, method=None, *, enforce_lookback=False):
    """Core HO policy apply. Used on Attendance insert/update and after checkin.

    enforce_lookback=True → only recent dates (checkin / on_update re-apply).
    enforce_lookback=False → after_insert of a new Attendance for any date (create-time only).
    """
    if not doc or not doc.employee:
        return

    if not is_head_office_employee(doc.employee):
        return

    if frappe.flags.get("skip_head_office_attendance_validation"):
        return

    if frappe.flags.get("in_head_office_attendance_policy"):
        return

    if enforce_lookback and not _within_reapply_window(doc.attendance_date):
        return

    # HR amend, Attendance Request, Leave, and a form save keep the status already saved.
    # Insert, submit, and a later checkin all come through this function.
    if getattr(doc, "amended_from", None):
        return
    if getattr(doc, "attendance_request", None) or getattr(doc, "leave_application", None):
        return
    if _is_manual_attendance(doc):
        return

    if getattr(doc, "docstatus", None) == 2:
        return
    logs = get_checkin_logs(doc.employee, doc.attendance_date)
    if not logs:
        return

    working_hours, status, half_day_status, late_entry, early_exit = compute_head_office_status(
        doc.attendance_date, logs, doc.leave_application, employee=doc.employee
    )
    if status is None:
        return
    

    frappe.flags.in_head_office_attendance_policy = True
    try:
        apply_attendance_status(
            doc, working_hours, status, half_day_status, logs, late_entry, early_exit
        )
    finally:
        frappe.flags.in_head_office_attendance_policy = False


def validate_half_day_attendance(doc, method=None):
    """Attendance after_insert — apply policy at create time (any date)."""
    _ensure_manual_attendance_log(doc)
    apply_head_office_policy_to_attendance(doc, method, enforce_lookback=False)


def reapply_half_day_attendance_on_update(doc, method=None):
    """Attendance on_update — re-apply only for recent dates (no old history rewrite)."""
    _ensure_manual_attendance_log(doc)
    if doc.docstatus != 1:
        return
    apply_head_office_policy_to_attendance(doc, method, enforce_lookback=True)


def reapply_half_day_attendance_on_checkin(doc, method=None):
    """Employee Checkin after_insert/on_update — refresh linked day's HO attendance.

    Shift auto-attendance often updates Attendance via db.set_value (no doc events).
    Checkin hooks catch punches that arrive after attendance was already created.
    Does not modify attendance older than REAPPLY_LOOKBACK_DAYS.
    """
    if not doc.employee or not doc.time:
        return

    if frappe.flags.get("skip_head_office_attendance_validation"):
        return

    if not is_head_office_employee(doc.employee):
        return

    attendance_date = getdate(doc.time)
    if not _within_reapply_window(attendance_date):
        return

    att_name = frappe.db.exists(
        "Attendance",
        {
            "employee": doc.employee,
            "attendance_date": attendance_date,
            "docstatus": 1,
        },
    )
    if not att_name:
        return

    att = frappe.get_doc("Attendance", att_name)
    apply_head_office_policy_to_attendance(att, method, enforce_lookback=True)

# import frappe
# from frappe.utils import add_days, flt, getdate, today

# from vaaman_hr.vaaman_hr.head_office_policy import (
#   compute_head_office_status,
#   get_checkin_logs,
#   get_policy_punch_times,
#   is_exempt_from_head_office_policy,
#   is_head_office_employee,
# )

# # Re-apply only for recent days so historical attendance is not rewritten
# # when late checkins / sync catch up for old dates.
# REAPPLY_LOOKBACK_DAYS = 7

# def apply_attendance_status(doc, working_hours, status, half_day_status, logs, late_entry=0, early_exit=0):
#   in_dt, out_dt = get_policy_punch_times(logs) if logs else (None, None)

#   values = {
#       "working_hours": flt(working_hours),
#       "status": status,
#       "half_day_status": half_day_status or "",
#       "late_entry": late_entry,
#       "early_exit": early_exit,
#   }
#   if in_dt:
#       values["in_time"] = in_dt
#   if out_dt:
#       values["out_time"] = out_dt

#   # Skip write if nothing changed (avoids noisy updates / recursive hooks)
#   changed = False
#   for field, value in values.items():
#       current = doc.get(field)
#       if field in ("working_hours",):
#           if flt(current) != flt(value):
#               changed = True
#               break
#       elif str(current or "") != str(value or ""):
#           changed = True
#           break
#   if not changed:
#       return

#   frappe.db.set_value("Attendance", doc.name, values, update_modified=False)
#   doc.working_hours = flt(working_hours)
#   doc.status = status
#   doc.half_day_status = half_day_status or ""
#   doc.late_entry = late_entry
#   doc.early_exit = early_exit


# def _within_reapply_window(attendance_date):
#   """True for today and the last REAPPLY_LOOKBACK_DAYS — not older history."""
#   return getdate(attendance_date) >= getdate(add_days(today(), -REAPPLY_LOOKBACK_DAYS))


# def apply_head_office_policy_to_attendance(doc, method=None, *, enforce_lookback=False):
#   """Core HO policy apply. Used on Attendance insert/update and after checkin.

#   enforce_lookback=True → only recent dates (checkin / on_update re-apply).
#   enforce_lookback=False → after_insert of a new Attendance for any date (create-time only).
#   """
#   if not doc or not doc.employee:
#       return

#   if not is_head_office_employee(doc.employee):
#       return

#   if frappe.flags.get("skip_head_office_attendance_validation"):
#       return

#   if frappe.flags.get("in_head_office_attendance_policy"):
#       return

#   if enforce_lookback and not _within_reapply_window(doc.attendance_date):
#       return

#   # Attendance Request or Leave Application — do not override
#   if is_exempt_from_head_office_policy(doc):
#       return

#   if getattr(doc, "docstatus", None) == 2:
#       return

#   logs = get_checkin_logs(doc.employee, doc.attendance_date)
#   if not logs:
#       return

#   working_hours, status, half_day_status, late_entry, early_exit = compute_head_office_status(
#       doc.attendance_date, logs, doc.leave_application, employee=doc.employee
#   )
#   if status is None:
#       return

#   frappe.flags.in_head_office_attendance_policy = True
#   try:
#       apply_attendance_status(
#           doc, working_hours, status, half_day_status, logs, late_entry, early_exit
#       )
#   finally:
#       frappe.flags.in_head_office_attendance_policy = False


# def validate_half_day_attendance(doc, method=None):
#   """Attendance after_insert — apply policy at create time (any date)."""
#   apply_head_office_policy_to_attendance(doc, method, enforce_lookback=False)


# def reapply_half_day_attendance_on_update(doc, method=None):
#   """Attendance on_update — re-apply only for recent dates (no old history rewrite)."""
#   if doc.docstatus != 1:
#       return
#   apply_head_office_policy_to_attendance(doc, method, enforce_lookback=True)


# def reapply_half_day_attendance_on_checkin(doc, method=None):
#   """Employee Checkin after_insert/on_update — refresh linked day's HO attendance.

#   Shift auto-attendance often updates Attendance via db.set_value (no doc events).
#   Checkin hooks catch punches that arrive after attendance was already created.
#   Does not modify attendance older than REAPPLY_LOOKBACK_DAYS.
#   """
#   if not doc.employee or not doc.time:
#       return

#   if frappe.flags.get("skip_head_office_attendance_validation"):
#       return

#   if not is_head_office_employee(doc.employee):
#       return

#   attendance_date = getdate(doc.time)
#   if not _within_reapply_window(attendance_date):
#       return

#   att_name = frappe.db.exists(
#       "Attendance",
#       {
#           "employee": doc.employee,
#           "attendance_date": attendance_date,
#           "docstatus": 1,
#       },
#   )
#   if not att_name:
#       return

#   att = frappe.get_doc("Attendance", att_name)
#   apply_head_office_policy_to_attendance(att, method, enforce_lookback=True)
