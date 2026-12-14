# import frappe
# from frappe.utils import getdate

# from hrms.hr.doctype.leave_application.leave_application import LeaveApplication

# from vaaman_hr.overrides.attendance_utils import (
# 	cancel_leave_attendance,
# 	relink_checkins_from_cancelled_attendance,
# )

# class CustomLeaveApplication(LeaveApplication):
# 	def cancel_attendance(self):
# 		"""Properly cancel attendance so checkins are handled; avoid silent db_set-only cancel."""
# 		if self.docstatus != 2:
# 			return
# 		cancel_leave_attendance(
# 			self.employee, self.from_date, self.to_date, leave_application=self.name
# 		)

# 	def create_or_update_attendance(self, attendance_name, date):
# 		status = (
# 			"Half Day"
# 			if self.half_day_date and getdate(date) == getdate(self.half_day_date)
# 			else "On Leave"
# 		)

# 		if attendance_name:
# 			super().create_or_update_attendance(attendance_name, date)
# 			# If existing Half Day already had punches, keep Other Half Present locked
# 			doc = frappe.get_doc("Attendance", attendance_name)
# 			if doc.status == "Half Day" and (doc.in_time or doc.out_time):
# 				frappe.db.set_value(
# 					"Attendance",
# 					doc.name,
# 					{"half_day_status": "Present", "modify_half_day_status": 0},
# 					update_modified=False,
# 				)
# 			return

# 		# New attendance (e.g. after previous leave attendance was cancelled)
# 		doc = frappe.new_doc("Attendance")
# 		doc.employee = self.employee
# 		doc.employee_name = self.employee_name
# 		doc.attendance_date = date
# 		doc.company = self.company
# 		doc.leave_type = self.leave_type
# 		doc.leave_application = self.name
# 		doc.status = status
# 		doc.half_day_status = "Absent" if status == "Half Day" else None
# 		doc.modify_half_day_status = 1 if status == "Half Day" else 0
# 		branch = frappe.db.get_value("Employee", self.employee, "branch")
# 		if branch and hasattr(doc, "custom_branch"):
# 			doc.custom_branch = branch
# 		doc.flags.ignore_validate = True
# 		frappe.flags.skip_head_office_attendance_validation = True
# 		try:
# 			doc.insert(ignore_permissions=True)
# 			doc.submit()
# 		finally:
# 			frappe.flags.skip_head_office_attendance_validation = False
   
		
# 		relink_checkins_from_cancelled_attendance(self.employee, doc, date)
import frappe
from frappe.utils import getdate

from hrms.hr.doctype.leave_application.leave_application import LeaveApplication

from vaaman_hr.overrides.attendance_utils import (
    cancel_leave_attendance,
    relink_checkins_from_cancelled_attendance,
)

class CustomLeaveApplication(LeaveApplication):

    def cancel_attendance(self):
        """Properly cancel attendance so checkins are handled; avoid silent db_set-only cancel."""
        if self.docstatus != 2:
            return

        cancel_leave_attendance(
            self.employee, self.from_date, self.to_date, leave_application=self.name,
        )

    def create_or_update_attendance(self, attendance_name, date):
        status = (
            "Half Day"
            if self.half_day_date and getdate(date) == getdate(self.half_day_date)
            else "On Leave"
        )

        # ---------------------------------------------------------
        # EXISTING ATTENDANCE
        # ---------------------------------------------------------
        if attendance_name:
            super().create_or_update_attendance(attendance_name, date)

            doc = frappe.get_doc("Attendance", attendance_name)

            branch = frappe.db.get_value("Employee",self.employee,"branch",)

            # -----------------------------------------------------
            # OTHER BRANCHES
            # Head Office leave status stays as the leave saved it.
            # -----------------------------------------------------
            if branch != "Head Office" and doc.status == "Half Day" and (doc.in_time or doc.out_time):
                frappe.db.set_value(
                    "Attendance",
                    doc.name,
                    { "half_day_status": "Present", "modify_half_day_status": 0,},
                    update_modified=False,
                )

            return

        # ---------------------------------------------------------
        # NEW ATTENDANCE
        # ---------------------------------------------------------
        doc = frappe.new_doc("Attendance")
        doc.employee = self.employee
        doc.employee_name = self.employee_name
        doc.attendance_date = date
        doc.company = self.company
        doc.leave_type = self.leave_type
        doc.leave_application = self.name
        doc.status = status
        doc.half_day_status = "Absent" if status == "Half Day" else None
        doc.modify_half_day_status = 1 if status == "Half Day" else 0

        branch = frappe.db.get_value("Employee",self.employee,"branch",)

        if branch and hasattr(doc, "custom_branch"):
            doc.custom_branch = branch

        doc.flags.ignore_validate = True

        frappe.flags.skip_head_office_attendance_validation = True

        try:
            doc.insert(ignore_permissions=True)
            doc.submit()
        finally:
            frappe.flags.skip_head_office_attendance_validation = False

        relink_checkins_from_cancelled_attendance(self.employee, doc, date,)
import frappe
from frappe.utils import getdate

from hrms.hr.doctype.leave_application.leave_application import LeaveApplication
from hrms.hr.utils import validate_active_employee

from vaaman_hr.overrides.attendance_utils import (
    cancel_leave_attendance,
    relink_checkins_from_cancelled_attendance,
)

class CustomLeaveApplication(LeaveApplication):

    def validate(self):
        # HRMS runs validate_balance_leaves() before validate_leave_overlap(), so an
        # overlapping leave for an employee with ~0 balance shows "Insufficient Balance".
        # Run the (read-only) overlap check first so the duplicate/overlap error wins.
        validate_active_employee(self.employee)
        self.validate_dates()
        self.validate_leave_overlap()
        super().validate()

    def cancel_attendance(self):
        """Properly cancel attendance so checkins are handled; avoid silent db_set-only cancel."""
        if self.docstatus != 2:
            return

        cancel_leave_attendance(
            self.employee, self.from_date, self.to_date, leave_application=self.name,
        )

    def create_or_update_attendance(self, attendance_name, date):
        status = (
            "Half Day"
            if self.half_day_date and getdate(date) == getdate(self.half_day_date)
            else "On Leave"
        )

        # ---------------------------------------------------------
        # EXISTING ATTENDANCE
        # ---------------------------------------------------------
        if attendance_name:
            super().create_or_update_attendance(attendance_name, date)

            doc = frappe.get_doc("Attendance", attendance_name)

            branch = frappe.db.get_value("Employee",self.employee,"branch",)

            # -----------------------------------------------------
            # HEAD OFFICE
            # Leave status stays as saved. These two cases still force Present.
            # -----------------------------------------------------
            if branch == "Head Office":
                # Set other half as Present for Attendance Request + Half Day Leave case
                if (
                    doc.status == "Half Day"
                    and doc.attendance_request
                    and doc.leave_application
                    and doc.half_day_status == "Absent"
                ):
                    frappe.db.set_value(
                        "Attendance",
                        doc.name,
                        {
                            "half_day_status": "Present",
                            "modify_half_day_status": 1,
                        },
                        update_modified=False,
                    )
                if doc.status == "Half Day" and doc.leave_application:
                    half_day_leave_count = frappe.db.count(
                        "Leave Application",
                        filters={
                            "employee": self.employee,
                            "half_day": 1,
                            "half_day_date": date,
                            "docstatus": 1,
                        },
                    )
                    if half_day_leave_count > 1:
                        frappe.db.set_value(
                            "Attendance",
                            doc.name,
                            {
                                "half_day_status": "Present",
                                "modify_half_day_status": 1,
                            },
                            update_modified=False,
                        )
            # -----------------------------------------------------
            # OTHER BRANCHES
            # Keep existing behavior unchanged.
            # -----------------------------------------------------
            elif doc.status == "Half Day" and (doc.in_time or doc.out_time):
                frappe.db.set_value(
                    "Attendance",
                    doc.name,
                    { "half_day_status": "Present", "modify_half_day_status": 0,},
                    update_modified=False,
                )

            return

        # ---------------------------------------------------------
        # NEW ATTENDANCE
        # ---------------------------------------------------------
        doc = frappe.new_doc("Attendance")
        doc.employee = self.employee
        doc.employee_name = self.employee_name
        doc.attendance_date = date
        doc.company = self.company
        doc.leave_type = self.leave_type
        doc.leave_application = self.name
        doc.status = status
        doc.half_day_status = "Absent" if status == "Half Day" else None
        doc.modify_half_day_status = 1 if status == "Half Day" else 0

        branch = frappe.db.get_value("Employee",self.employee,"branch",)

        if branch and hasattr(doc, "custom_branch"):
            doc.custom_branch = branch

        doc.flags.ignore_validate = True

        frappe.flags.skip_head_office_attendance_validation = True

        try:
            doc.insert(ignore_permissions=True)
            doc.submit()
        finally:
            frappe.flags.skip_head_office_attendance_validation = False

        relink_checkins_from_cancelled_attendance(self.employee, doc, date,)



