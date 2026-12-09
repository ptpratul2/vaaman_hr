"""Stop Shift Type Mark Attendance from rewriting protected Head Office attendance.

HRMS closes the other half with db.set_value. That skips Attendance hooks, so
leave, attendance request, an amend, and a manual form save were overwritten.
"""

from datetime import datetime

import frappe
from frappe.utils import get_datetime, get_time, getdate

from hrms.hr.doctype.shift_assignment.shift_assignment import get_employee_shift
from hrms.hr.doctype.shift_type.shift_type import ShiftType

from vaaman_hr.vaaman_hr.half_day_leaves import is_protected_from_shift_auto_attendance
from vaaman_hr.vaaman_hr.head_office_policy import is_head_office_employee


def install_shift_attendance_guard():
    """Link punches onto a protected half day, and do not change its status."""
    import hrms.hr.doctype.employee_checkin.employee_checkin as checkin_mod
    import hrms.hr.doctype.shift_type.shift_type as shift_mod

    current = shift_mod.mark_attendance_and_link_log
    if getattr(current, "_vaaman_guard", False):
        return

    original = checkin_mod.mark_attendance_and_link_log

    def guarded(
        logs,
        attendance_status,
        attendance_date,
        working_hours=None,
        late_entry=False,
        early_exit=False,
        in_time=None,
        out_time=None,
        shift=None,
        overtime_type=None,
    ):
        if attendance_status != "Skip" and logs:
            employee = logs[0].employee
            if is_head_office_employee(employee):
                existing = checkin_mod.get_existing_half_day_attendance(employee, attendance_date)
                if existing and is_protected_from_shift_auto_attendance(existing):
                    checkin_mod.update_attendance_in_checkins(
                        [row.name for row in logs], existing.name
                    )
                    return existing
        return original(
            logs,
            attendance_status,
            attendance_date,
            working_hours,
            late_entry,
            early_exit,
            in_time,
            out_time,
            shift,
            overtime_type,
        )

    guarded._vaaman_guard = True
    checkin_mod.mark_attendance_and_link_log = guarded
    shift_mod.mark_attendance_and_link_log = guarded


class CustomShiftType(ShiftType):
    def process_auto_attendance(self, is_manually_triggered=False):
        install_shift_attendance_guard()
        return super().process_auto_attendance(is_manually_triggered)

    def mark_absent_for_half_day_dates(self, employee):
        if not is_head_office_employee(employee):
            return super().mark_absent_for_half_day_dates(employee)

        half_day_attendances = frappe.get_all(
            "Attendance",
            filters={
                "employee": employee,
                "status": "Half Day",
                "modify_half_day_status": 1,
                "attendance_date": ["<=", getdate(self.last_sync_of_checkin)],
            },
            fields=[
                "name",
                "employee",
                "attendance_date",
                "attendance_request",
                "leave_application",
                "amended_from",
            ],
        )
        start_time = get_time(self.start_time)
        last_sync_of_checkin = get_datetime(self.last_sync_of_checkin)
        for attendance in half_day_attendances:
            if is_protected_from_shift_auto_attendance(attendance):
                continue
            timestamp = datetime.combine(attendance.attendance_date, start_time)
            shift_details = get_employee_shift(employee, timestamp, True)
            if (
                shift_details
                and shift_details.shift_type.name == self.name
                and shift_details.actual_end < last_sync_of_checkin
            ):
                frappe.db.set_value(
                    "Attendance",
                    attendance.name,
                    {"shift": self.name, "half_day_status": "Absent", "modify_half_day_status": 0},
                )
                frappe.get_doc(
                    {
                        "doctype": "Comment",
                        "comment_type": "Comment",
                        "reference_doctype": "Attendance",
                        "reference_name": attendance.name,
                        "content": frappe._(
                            "Employee was marked Absent for other half due to missing Employee Checkins."
                        ),
                    }
                ).insert(ignore_permissions=True)


install_shift_attendance_guard()
