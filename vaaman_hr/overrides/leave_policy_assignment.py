import frappe
from frappe import _
from frappe.model.meta import get_field_precision
from frappe.utils import add_months, flt, formatdate, get_first_day, getdate

from hrms.hr.doctype.leave_policy_assignment.leave_policy_assignment import (
	LeavePolicyAssignment,
)

PRORATED_LEAVE_TYPES = frozenset({"Casual Leave", "Sick Leave"})


def get_eligibility_start_date(date_of_joining):
	"""First eligible month per Vaaman policy (aligned with leave application server script)."""
	doj = getdate(date_of_joining)
	if doj.day <= 15:
		return get_first_day(doj)
	return get_first_day(add_months(doj, 1))


def get_months_in_period(from_date, to_date):
	from_date = getdate(from_date)
	to_date = getdate(to_date)
	return (to_date.year - from_date.year) * 12 + (to_date.month - from_date.month) + 1


def get_proration_start_date(from_date, date_of_joining):
	"""Later of the assignment start and the employee's CL/SL eligibility start."""
	start = getdate(from_date)
	if not date_of_joining:
		return start

	eligibility_start = getdate(get_eligibility_start_date(date_of_joining))
	if eligibility_start > start:
		return eligibility_start
	return start


def calculate_monthly_prorated_leaves(annual_allocation, from_date, to_date):
	"""annual_allocation / 12 * months in assignment period."""
	annual_allocation = flt(annual_allocation)
	if not annual_allocation:
		return 0

	months = get_months_in_period(from_date, to_date)
	if months >= 12:
		return annual_allocation

	return annual_allocation / 12.0 * months


class CustomLeavePolicyAssignment(LeavePolicyAssignment):
	def validate(self):
		super().validate()
		self.validate_calendar_year_period()

	def validate_calendar_year_period(self):
		"""Vaaman leave is allocated year-wise, from 1 Jan to 31 Dec."""
		if not self.effective_from or not self.effective_to:
			frappe.throw(_("Effective From and Effective To are required for leave allocation."))

		effective_from = getdate(self.effective_from)
		effective_to = getdate(self.effective_to)
		year_end = getdate(f"{effective_from.year}-12-31")

		if effective_to < effective_from:
			frappe.throw(
				_("Effective To {0} cannot be before Effective From {1}.").format(
					frappe.bold(formatdate(effective_to)),
					frappe.bold(formatdate(effective_from)),
				)
			)

		if effective_to > year_end:
			frappe.throw(
				_(
					"Leave allocation is year-wise. Effective To must be on or before {0}. This assignment ends on {1}."
				).format(
					frappe.bold(formatdate(year_end)),
					frappe.bold(formatdate(effective_to)),
				)
			)

	def set_dates(self):
		super().set_dates()

		if not self.employee:
			return

		date_of_joining = frappe.db.get_value("Employee", self.employee, "date_of_joining")
		if not date_of_joining:
			return

		if self.assignment_based_on == "Joining Date":
			eligibility_start = getdate(get_eligibility_start_date(date_of_joining))
			self.effective_from = eligibility_start
			# 16-31 Dec joiners become eligible on 1 Jan of the next year.
			# Keep the assignment inside that eligibility year.
			if not self.effective_to or getdate(self.effective_to) < eligibility_start:
				self.effective_to = getdate(f"{eligibility_start.year}-12-31")
			return

		if not self.effective_from:
			return

		# Leave Period and blank assignments keep the chosen period, but a mid-year
		# joiner must not start CL/SL before the eligibility month.
		proration_start = get_proration_start_date(self.effective_from, date_of_joining)
		if self.effective_to and proration_start > getdate(self.effective_to):
			return
		self.effective_from = proration_start

	def get_new_leaves(self, annual_allocation, leave_details, date_of_joining):
		if leave_details.name in PRORATED_LEAVE_TYPES:
			precision = get_field_precision(
				frappe.get_meta("Leave Allocation").get_field("new_leaves_allocated")
			)
			proration_start = get_proration_start_date(self.effective_from, date_of_joining)
			if self.effective_to and getdate(proration_start) > getdate(self.effective_to):
				return 0

			new_leaves_allocated = calculate_monthly_prorated_leaves(
				annual_allocation,
				proration_start,
				self.effective_to,
			)
			new_leaves_allocated = min(new_leaves_allocated, flt(annual_allocation))
			return flt(new_leaves_allocated, precision)

		return super().get_new_leaves(annual_allocation, leave_details, date_of_joining)
