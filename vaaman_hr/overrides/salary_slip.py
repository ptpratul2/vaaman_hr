import re
import io
import json
import zipfile
from datetime import timedelta
import frappe
from frappe import _
from frappe.query_builder.functions import Count
from frappe.utils import cint, flt, getdate, now_datetime
from packaging import version

from hrms.payroll.doctype.salary_slip.salary_slip import(
    SalarySlip as ERPNextSalarySlip,
    get_additional_salaries,
    get_salary_component_data,
)
from hrms.payroll.utils import _safe_eval

# ==========================================
# VERSION DETECTION
# ==========================================
HRMS_VERSION = version.parse(frappe.get_attr("hrms.__version__"))

# ==========================================
# HOLIDAY FUNCTION COMPATIBILITY
# ==========================================
try:
    from hrms.hr.utils import get_holiday_dates_for_employee

    def get_employee_holidays(employee, start_date, end_date):
        return get_holiday_dates_for_employee(employee, start_date, end_date)

except ImportError:
    from erpnext.setup.doctype.employee.employee import get_holiday_list_for_employee
    from hrms.utils.holiday_list import get_holiday_dates_between

    def get_employee_holidays(employee, start_date, end_date):
        holiday_list = get_holiday_list_for_employee(employee)
        return get_holiday_dates_between(holiday_list, start_date, end_date)


def get_employee_holiday_list_name(employee, start_date, end_date):
    """v15: holiday list on Employee. v16: Holiday List Assignment."""
    if HRMS_VERSION.major >= 16:
        return frappe.db.get_value(
            "Holiday List Assignment",
            {
                "applicable_for": "Employee",
                "assigned_to": employee,
                "from_date": ["<=", end_date],
                "docstatus": 1,
            },
            "holiday_list",
            order_by="from_date desc",
        )

    return frappe.db.get_value("Employee", employee, "holiday_list")


PAID_LEAVE_TYPES = {
    "Compensatory Off",
    "Maternity Leave",
    "Special Leave",
    "Privilege Leave",
    "Sick Leave",
    "Casual Leave",
    "Sick Leave - Zinc",
    "Festival Leave",
    "Privilege Leave - Lanjigarh",
}


class CustomSalarySlip(ERPNextSalarySlip):

    def call_super_working_days(self, lwp=None, for_preview=0, lwp_days_corrected=None):
        if HRMS_VERSION.major >= 16:
            return super().get_working_days_details(lwp, for_preview, lwp_days_corrected)

        return super().get_working_days_details(lwp, for_preview)

    def calculate_net_pay(self, skip_tax_breakup_computation: bool = False):
        """Refresh slip inputs, then evaluate formulas.

        Overtime and weekly off used to be written in validate/before_save hooks,
        which run after this method. Formulas then saw the previous save's values.
        Inputs are set here so the first calculation of a slip is already correct.
        One extra pass runs only when a value produced by the first pass
        (custom_paid_days or rounded gross) changed, because some earnings read
        those fields from the snapshot taken at the start of the pass.
        """
        if getattr(self.flags, "vaaman_in_net_pay", False):
            return super().calculate_net_pay(skip_tax_breakup_computation=skip_tax_breakup_computation)

        self.flags.vaaman_in_net_pay = True
        try:
            self._prepare_formula_inputs()
            paid_before = flt(self.custom_paid_days)
            rounded_before = flt(self.custom_rounded_gross_pay)
            super().calculate_net_pay(skip_tax_breakup_computation=skip_tax_breakup_computation)
            rounded = round(self.gross_pay or 0)
            self.custom_rounded_gross_pay = rounded
            if flt(self.custom_paid_days) != paid_before or flt(rounded) != rounded_before:
                super().calculate_net_pay(skip_tax_breakup_computation=skip_tax_breakup_computation)
                self.custom_rounded_gross_pay = round(self.gross_pay or 0)
        finally:
            self.flags.vaaman_in_net_pay = False

    def _prepare_formula_inputs(self):
        from vaaman_hr.vaaman_hr.salary_slip_hooks import set_overtime_hours
        from vaaman_hr.vaaman_hr.weekly_off import set_weekly_off_fields

        set_overtime_hours(self)
        set_weekly_off_fields(self)
        self._set_night_shift_count()

    def _set_night_shift_count(self):
        """Count submitted Attendance with Night Shift checked in the slip period."""
        if not self.employee or not self.start_date or not self.end_date:
            return

        self.custom_night_shift = frappe.db.count(
            "Attendance",
            {
                "employee": self.employee,
                "attendance_date": ["between", [self.start_date, self.end_date]],
                "docstatus": 1,
                "status": "Present",
                "custom_night_shift": 1,
            },
        )

    @frappe.whitelist()
    def recalculate_salary_slip(self):
        """Rebuild a draft slip from current attendance, overtime and additional salary."""
        if self.docstatus != 0:
            frappe.throw(_("Only a draft Salary Slip can be recalculated."))
        if not self.employee or not self.start_date or not self.end_date:
            frappe.throw(_("Employee, start date and end date are required."))

        self.set("earnings", [])
        self.set("deductions", [])
        self.set("employer_contributions", [])
        if self.meta.has_field("loans"):
            self.set("loans", [])
        self.save()
        return self.name

    def add_additional_salary_components(self, component_type):
        additional_salaries = get_additional_salaries(
            self.employee, self.start_date, self.end_date, component_type
        )

        for additional_salary in additional_salaries:
            component_data = get_salary_component_data(additional_salary.component)
            # Keep zero Additional Salary rows so overwrite-to-0 can replace the
            # structure amount. Core HRMS skips these when remove_if_zero_valued.
            self.update_component_row(
                component_data,
                additional_salary.amount,
                component_type,
                additional_salary,
                is_recurring=additional_salary.is_recurring,
                remove_if_zero_valued=frappe.get_cached_value(
                    "Salary Component", additional_salary.component, "remove_if_zero_valued"
                ),
            )

            if component_type == "earnings" and hasattr(self, "benefit_ledger_components"):
                if (
                    additional_salary.ref_doctype == "Employee Benefit Claim"
                    and component_data.get("is_flexible_benefit")
                ) or component_data.get("accrual_component"):
                    if additional_salary.ref_doctype == "Employee Benefit Claim":
                        remarks = f"Payout against Employee Benefit Claim {additional_salary.ref_docname}"
                        flexible_benefit = 1
                    else:
                        remarks = "Accrual Component payout via Additional Salary"
                        flexible_benefit = 0

                    self.benefit_ledger_components.append(
                        {
                            "salary_component": additional_salary.component,
                            "amount": additional_salary.amount,
                            "is_accrual": 0,
                            "transaction_type": "Payout",
                            "flexible_benefit": flexible_benefit,
                            "remarks": remarks,
                        }
                    )


    def update_component_row(
        self,
        component_data,
        amount,
        component_type,
        additional_salary=None,
        is_recurring=0,
        data=None,
        default_amount=None,
        remove_if_zero_valued=None,
    ):
        component_row = None
        for d in self.get(component_type):
            if d.salary_component != component_data.salary_component:
                continue

            if (not d.additional_salary and (not additional_salary or additional_salary.overwrite)) or (
                additional_salary and additional_salary.name == d.additional_salary
            ):
                component_row = d
                break

        if additional_salary and additional_salary.overwrite:
            # Additional Salary with overwrite checked, remove default rows of same component
            self.set(
                component_type,
                [
                    d
                    for d in self.get(component_type)
                    if d.salary_component != component_data.salary_component
                    or (d.additional_salary and additional_salary.name != d.additional_salary)
                    or d == component_row
                ],
            )

        if not component_row:
            overwrite_to_zero = additional_salary and additional_salary.overwrite and flt(amount) == 0
            if not (amount or default_amount) and remove_if_zero_valued and not overwrite_to_zero:
                return

            component_row = self.append(component_type)
            salary_detail_meta = frappe.get_meta("Salary Detail")
            for attr in (
                "depends_on_payment_days",
                "salary_component",
                "abbr",
                "do_not_include_in_total",
                "do_not_include_in_accounts",
                "accrual_component",
                "is_tax_applicable",
                "is_flexible_benefit",
                "variable_based_on_taxable_salary",
                "exempted_from_income_tax",
            ):
                if salary_detail_meta.has_field(attr):
                    component_row.set(attr, component_data.get(attr))

        if additional_salary:
            if additional_salary.overwrite:
                component_row.additional_amount = flt(
                    flt(amount) - flt(component_row.get("default_amount", 0)),
                    component_row.precision("additional_amount"),
                )
            else:
                component_row.default_amount = 0
                component_row.additional_amount = amount

            component_row.is_recurring_additional_salary = is_recurring
            component_row.additional_salary = additional_salary.name
            component_row.deduct_full_tax_on_selected_payroll_date = (
                additional_salary.deduct_full_tax_on_selected_payroll_date
            )
        else:
            component_row.default_amount = default_amount or amount
            component_row.additional_amount = 0
            component_row.deduct_full_tax_on_selected_payroll_date = (
                component_data.deduct_full_tax_on_selected_payroll_date
            )

        component_row.amount = amount

        # Skip payment days so:
        # - Additional Salary overwrite of 0 stays 0 (core would treat blank amount
        #   as additional_amount and also drop the row when remove_if_zero_valued)
        # - Arrear / Payroll Correction / Benefit Claim amounts are already final
        # - Accrual components (HRMS v16+) are paid from prior-cycle accruals
        skip_payment_days_adjustment = (
            (additional_salary and additional_salary.overwrite and flt(amount) == 0)
            or (
                additional_salary
                and additional_salary.get("ref_doctype")
                in ["Arrear", "Payroll Correction", "Employee Benefit Claim"]
            )
            or component_row.get("accrual_component")
        )

        if not skip_payment_days_adjustment:
            self.update_component_amount_based_on_payment_days(component_row, remove_if_zero_valued)

        if data:
            data[component_row.abbr] = component_row.amount

    def get_amount_based_on_payment_days(self, row):
        amount, additional_amount = super().get_amount_based_on_payment_days(row)
        # Core HRMS: if amount is 0 but additional_amount is set, use additional_amount.
        # That breaks Additional Salary overwrite-to-0, where additional_amount is
        # (0 - default) and would wrongly subtract from gross_pay.
        if (
            row.additional_salary
            and flt(row.amount) == 0
            and flt(row.additional_amount) != 0
            and flt(amount) == flt(row.additional_amount)
        ):
            return 0.0, 0.0
        return amount, additional_amount

    def _get_payroll_settings(self):
        return frappe.get_cached_value(
            "Payroll Settings",
            None,
            (
                "payroll_based_on",
                "include_holidays_in_total_working_days",
                "consider_marked_attendance_on_holidays",
                "daily_wages_fraction_for_half_day",
                "consider_unmarked_attendance_as",
            ),
            as_dict=1,
        )

    def _is_worker_structure(self, salary_structure):
        return salary_structure and "worker" in salary_structure.lower()

    def _is_current_month_joining(self, start_date=None, end_date=None, joining_date=None, ssa_flag=0):
        """True when DOJ falls in this payroll month (auto). SSA flag is fallback only if DOJ is missing."""
        start_date = getdate(start_date or self.start_date)
        end_date = getdate(end_date or self.end_date)
        if joining_date:
            joining_date = getdate(joining_date)
        elif self.joining_date:
            joining_date = getdate(self.joining_date)
        else:
            joining_date = None

        if joining_date and start_date <= joining_date <= end_date:
            return True
        return bool(cint(ssa_flag)) if not joining_date else False

    def _is_current_month_relieving(self, start_date=None, end_date=None, relieving_date=None):
        """True when relieving date falls within this payroll month."""
        start_date = getdate(start_date or self.start_date)
        end_date = getdate(end_date or self.end_date)
        relieving_date = getdate(relieving_date) if relieving_date else None

        return bool(relieving_date and start_date <= relieving_date <= end_date)

    def _set_days_zero_if_no_attendance(self, attendance_rows):
        """ Set Payment Days, Absent Days and Public Holiday to 0
        when no submitted Attendance records are available
        for the salary period."""
        if self.employee and not attendance_rows:
            self.payment_days = 0
            self.absent_days = 0
            self.custom_public_holiday = 0
            self.custom_ph_on_basic = 0


    def get_data_for_eval(self):
        data, default_data = super().get_data_for_eval()
        is_join_month = self._is_current_month_joining(
            ssa_flag=data.get("custom_current_month_joining")
        )
        data.custom_current_month_joining = 1 if is_join_month else 0
        default_data.custom_current_month_joining = data.custom_current_month_joining
        if self.joining_date:
            joining_date = getdate(self.joining_date)
            data.joining_date = joining_date
            default_data.joining_date = joining_date
        # Additional Salary overwrite is the earned amount. Seed it before formulas
        # in this pass so an earlier component (PF Employee) can read it. The
        # overwritten component's own formula still runs afterwards and would put
        # the standard amount back; add_structure_component restores the earned one
        # before the next formula (EPS / EDLI / ESIC Basic) is evaluated.
        for abbr, amount in self._overwrite_amounts_by_abbr().items():
            data[abbr] = amount
        # Earnings pass fills the snapshot after this method returns.
        if getattr(self, "_component_type_being_added", None) != "earnings":
            self._restore_referenced_statistical_components(data, default_data)
        return data, default_data

    def _restore_referenced_statistical_components(self, data, default_data):
        """Put back statistical abbrs that this pass's formulas actually reference.

        FULL BASIC (FB) and the other statistical earnings are not salary slip
        rows. The next pass rebuilds the formula context from slip rows, so an
        unreferenced abbr stays 0. A deduction such as ESIC Basic reads FB, and
        must see the value computed in the earnings pass.
        """
        earnings_data = getattr(self, "_earnings_eval_data", None)
        if not earnings_data:
            return
        evaluated = getattr(self, "_evaluated_components", None) or {}
        component_type = getattr(self, "_component_type_being_added", None)
        if component_type not in ("deductions", "employer_contributions"):
            return

        statistical_rows = [
            row
            for row in evaluated.get("earnings") or []
            if row.abbr
            and (row.statistical_component or row.accrual_component)
            and row.abbr in earnings_data
        ]
        if not statistical_rows:
            return

        texts = []
        for row in evaluated.get(component_type) or []:
            if row.formula:
                texts.append(row.formula)
            if row.condition:
                texts.append(row.condition)
        if not texts:
            return

        formula_text = "\n".join(texts)
        earnings_default = getattr(self, "_earnings_default_data", None) or {}
        for row in statistical_rows:
            if not re.search(rf"\b{re.escape(row.abbr)}\b", formula_text):
                continue
            data[row.abbr] = earnings_data[row.abbr]
            if row.abbr in earnings_default:
                default_data[row.abbr] = earnings_default[row.abbr]

    def add_structure_components(self, component_type):
        self._component_type_being_added = component_type
        super().add_structure_components(component_type)
        if component_type == "earnings":
            self._earnings_eval_data = frappe._dict(self.data)
            self._earnings_default_data = frappe._dict(getattr(self, "default_data", None) or {})
            # Statistical components aren't saved as slip rows, so capture PAID DAYS here (falls back to PAYMENT DAYS below).
            value = self._get_structure_component_value(component_type, "PAID DAYS")
            if value is None:
                value = self._get_structure_component_value(component_type, "PAYMENT DAYS")
            self.custom_paid_days = value or 0
            return

        if component_type != "deductions":
            return

        # ESIC Employee is listed before ESIC Basic, so the first pass still sees
        # the previous ESIC Basic. Run the deduction formulas once more now that
        # every deduction abbr holds its earned amount.
        evaluated = getattr(self, "_evaluated_components", None) or {}
        for struct_row in evaluated.get("deductions") or []:
            self.add_structure_component(struct_row, "deductions")
        self._refresh_earnings_that_use_deductions()

    def _refresh_earnings_that_use_deductions(self):
        """Recalculate earnings such as ESIC Employer once ESIC Basic is known."""
        earnings_data = getattr(self, "_earnings_eval_data", None)
        if not earnings_data or not getattr(self, "data", None):
            return
        evaluated = getattr(self, "_evaluated_components", None) or {}
        deduction_abbrs = [row.abbr for row in evaluated.get("deductions") or [] if row.abbr]
        if not deduction_abbrs:
            return

        merged = frappe._dict(earnings_data)
        for abbr in deduction_abbrs:
            if abbr in self.data:
                merged[abbr] = self.data[abbr]

        saved_data = self.data
        saved_type = self._component_type_being_added
        self.data = merged
        self._component_type_being_added = "earnings"
        try:
            for struct_row in evaluated.get("earnings") or []:
                if struct_row.statistical_component or struct_row.accrual_component:
                    continue
                formula = struct_row.formula or ""
                if not any(re.search(rf"\b{re.escape(abbr)}\b", formula) for abbr in deduction_abbrs):
                    continue
                self.add_structure_component(struct_row, "earnings")
        finally:
            self.data = saved_data
            self._component_type_being_added = saved_type

    def add_structure_component(self, struct_row, component_type):
        super().add_structure_component(struct_row, component_type)
        # A failed condition does not remove a row already stored on the slip,
        # so ESIC Employer stayed even when custom_esic is 0.
        if not self._structure_condition_met(struct_row):
            self.set(
                component_type,
                [
                    row
                    for row in self.get(component_type)
                    if row.salary_component != struct_row.salary_component
                    or row.get("additional_salary")
                ],
            )
            if struct_row.abbr and getattr(self, "data", None) is not None:
                self.data[struct_row.abbr] = 0
            return
        overwrites = self._overwrite_amounts_by_component()
        if struct_row.salary_component not in overwrites or not struct_row.abbr:
            return
        if not getattr(self, "data", None):
            return
        amount = overwrites[struct_row.salary_component]
        self.data[struct_row.abbr] = amount
        for row in self.get(component_type):
            if row.salary_component == struct_row.salary_component:
                row.amount = amount
                break

    def _structure_condition_met(self, struct_row):
        condition = struct_row.condition
        if not condition:
            return True
        return bool(
            _safe_eval(condition, getattr(self, "whitelisted_globals", None), getattr(self, "data", None))
        )

    def _overwrite_amounts_by_component(self):
        component_type = getattr(self, "_component_type_being_added", None)
        if not component_type or not self.employee or not self.start_date:
            return {}
        cache = getattr(self, "_overwrite_amount_cache", None)
        if cache is None:
            cache = {}
            self._overwrite_amount_cache = cache
        if component_type not in cache:
            rows = get_additional_salaries(
                self.employee, self.start_date, self.end_date, component_type
            )
            cache[component_type] = {
                d.component: flt(d.amount) for d in rows if d.overwrite
            }
        return cache[component_type]

    def _overwrite_amounts_by_abbr(self):
        by_component = self._overwrite_amounts_by_component()
        if not by_component:
            return {}
        evaluated = getattr(self, "_evaluated_components", None) or {}
        component_type = getattr(self, "_component_type_being_added", None)
        amounts = {}
        for struct_row in evaluated.get(component_type) or []:
            if struct_row.salary_component in by_component and struct_row.abbr:
                amounts[struct_row.abbr] = by_component[struct_row.salary_component]
        return amounts

    def _get_structure_component_value(self, component_type, component_name):
        # self.data defaults every component abbr to 0, so check the structure's rows instead to detect presence.
        # HRMS v16 stores evaluated rows on _evaluated_components; v15 uses the structure doc.
        evaluated = getattr(self, "_evaluated_components", None)
        rows = evaluated.get(component_type) if evaluated else None
        if not rows and getattr(self, "_salary_structure_doc", None):
            rows = self._salary_structure_doc.get(component_type)
        for struct_row in rows or []:
            if struct_row.salary_component == component_name:
                return self.data.get(struct_row.abbr, 0)
        return None

    def _count_payable_attendance_days(
        self,
        attendance_by_date,
        period_start,
        period_end,
        holidays,
        consider_unmarked_as,
        daily_wages_fraction_for_half_day,
        is_staff=False,
        national_holiday_dates=None,
        cancelled_only_dates=None,
    ):
        """Paid days = Present + paid leaves + half-days; excludes absent, LWP, weekly off.

        Unmarked national holidays on the employee calendar count as paid for all employees.
        If leave, present, or absent is marked on that date, attendance rules apply instead
        (workers who did not work on a national holiday are marked Absent).
        A date whose only attendance is cancelled is ignored, whatever its status was.
        """
        national_holiday_dates = national_holiday_dates or set()
        cancelled_only_dates = cancelled_only_dates or set()
        leave_type_map = self.get_leave_type_map()
        payable_days = 0
        current_date = period_start

        while current_date <= period_end:
            if current_date in cancelled_only_dates:
                current_date += timedelta(days=1)
                continue

            is_holiday = current_date in holidays
            row = attendance_by_date.get(current_date)

            if row:
                status = row.status
                if status == "Present":
                    payable_days += 1
                elif status == "Work From Home":
                    payable_days += 1
                elif status == "Weekly Off":
                    pass
                elif status == "On Leave":
                    leave_type = row.leave_type
                    if leave_type in leave_type_map and (
                        leave_type_map[leave_type].get("is_lwp") or leave_type_map[leave_type].get("is_ppl")
                    ):
                        pass
                    elif leave_type in PAID_LEAVE_TYPES or not leave_type:
                        payable_days += 1
                elif status == "Half Day":
                    # Align with HRMS default (payroll_based_on=Attendance):
                    # payment_days = working − LWP − absent − (Other Half Absent)×0.5
                    # So: paid leave + Other Half Present → full day (1.0)
                    is_lwp_or_ppl = row.leave_type in leave_type_map and (
                        leave_type_map[row.leave_type].get("is_lwp")
                        or leave_type_map[row.leave_type].get("is_ppl")
                    )
                    if row.half_day_status == "Absent":
                        if is_lwp_or_ppl:
                            # 0.5 LWP/PPL + 0.5 other-half absent → no pay for the day
                            pass
                        else:
                            # Paid-leave half or worked half only
                            payable_days += daily_wages_fraction_for_half_day
                    elif is_lwp_or_ppl:
                        # Unpaid leave half + other half Present → pay worked half only
                        equivalent_lwp = 1 - daily_wages_fraction_for_half_day
                        if leave_type_map[row.leave_type].get("is_ppl"):
                            frac = (
                                leave_type_map[row.leave_type].get(
                                    "fraction_of_daily_salary_per_leave"
                                )
                                or 1
                            )
                            equivalent_lwp *= frac
                        payable_days += 1 - equivalent_lwp
                    # No Leave Taken + Other Half Present += 0.5
                    elif not row.leave_type:
                        payable_days += daily_wages_fraction_for_half_day
                    else:
                        # Paid leave + Other Half Present (or Present without unpaid leave)
                        # → count as full present (HRMS default)
                        payable_days += 1
            elif current_date in national_holiday_dates:
                payable_days += 1
            elif consider_unmarked_as == "Present" and not is_holiday:
                if is_staff and current_date.weekday() == 6:
                    pass
                else:
                    payable_days += 1

            current_date += timedelta(days=1)

        return payable_days

    def _calculate_actual_lwp(self, payroll_settings, holidays, period_start, period_end):
        """Use standard HRMS LWP/PPL calculation from Leave Type master."""
        if not payroll_settings.payroll_based_on:
            frappe.throw(_("Please set Payroll based on in Payroll settings"))

        daily_wages_fraction_for_half_day = (
            flt(payroll_settings.daily_wages_fraction_for_half_day) or 0.5
        )
        consider_marked_attendance_on_holidays = (
            payroll_settings.include_holidays_in_total_working_days
            and payroll_settings.consider_marked_attendance_on_holidays
        )
        holidays_list = list(holidays)
        # HRMS counts a half-day holiday as half a working day, unless holidays
        # are already included in total working days.
        half_day_holidays = []
        if not cint(payroll_settings.include_holidays_in_total_working_days):
            half_day_holidays = self.get_half_day_holidays_for_employee(period_start, period_end)
        half_day_holiday_set = set(half_day_holidays)
        full_day_holidays = [date for date in holidays_list if date not in half_day_holiday_set]

        if payroll_settings.payroll_based_on == "Attendance":
            return self.calculate_lwp_ppl_and_absent_days_based_on_attendance(
                full_day_holidays,
                half_day_holidays,
                daily_wages_fraction_for_half_day,
                consider_marked_attendance_on_holidays,
            )[0]

        period_days = (period_end - period_start).days + 1
        working_days_list = [period_start + timedelta(days=day) for day in range(period_days)]

        return self.calculate_lwp_or_ppl_based_on_leave_application(
            full_day_holidays,
            half_day_holidays,
            working_days_list,
            daily_wages_fraction_for_half_day,
        )

    def _set_custom_paid_leaves(self, period_start=None, period_end=None, daily_wages_fraction_for_half_day=None):
        """Count paid leave days from attendance — independent of weekly_off_on_attendance."""
        if not self.employee:
            self.custom_paid_leaves = 0
            return

        if period_start is None or period_end is None:
            start_date = getdate(self.start_date)
            end_date = getdate(self.end_date)
            joining_date = getdate(self.joining_date) if self.joining_date else None
            relieving_date = getdate(self.relieving_date) if self.relieving_date else None
            period_start = max(start_date, joining_date) if joining_date else start_date
            period_end = min(end_date, relieving_date) if relieving_date else end_date

        if daily_wages_fraction_for_half_day is None:
            daily_wages_fraction_for_half_day = (
                flt(
                    frappe.db.get_single_value(
                        "Payroll Settings", "daily_wages_fraction_for_half_day"
                    )
                )
                or 0.5
            )

        if period_end < period_start:
            self.custom_paid_leaves = 0
            return

        attendance_rows = frappe.get_all(
            "Attendance",
            filters={
                "employee": self.employee,
                "attendance_date": ["between", [period_start, period_end]],
                "docstatus": 1,
                "status": ["in", ["On Leave", "Half Day"]],
                "leave_type": ["in", list(PAID_LEAVE_TYPES)],
            },
            fields=["status", "leave_type"],
        )

        paid_leaves = 0
        for row in attendance_rows:
            if row.status == "On Leave":
                paid_leaves += 1
            elif row.status == "Half Day":
                paid_leaves += daily_wages_fraction_for_half_day

        self.custom_paid_leaves = paid_leaves

    def get_working_days_details(self, lwp=None, for_preview=0, lwp_days_corrected=None):
        """
        Custom payment-days logic applies ONLY when:
        Salary Structure Assignment.weekly_off_on_attendance = 1

        Otherwise ERPNext default behavior is used.
        custom_paid_leaves is always computed from attendance.
        """
        if not self.employee:
            return self.call_super_working_days(lwp, for_preview, lwp_days_corrected)

        start_date = getdate(self.start_date)
        end_date = getdate(self.end_date)
        joining_date = getdate(self.joining_date) if self.joining_date else None
        relieving_date = getdate(self.relieving_date) if self.relieving_date else None

        ssa = frappe.db.get_value(
            "Salary Structure Assignment",
            {
                "employee": self.employee,
                "from_date": ["<=", end_date],
                "docstatus": 1,
            },
            [
                "weekly_off_on_attendance",
                "override_weekly_off_with_absent",
                "mark_absent_on_public_holiday",
                "custom_current_month_joining",
                "custom_mark_ph_on_basic",
                "salary_structure",
            ],
            order_by="from_date desc",
        )

        if not ssa:
            result = self.call_super_working_days(lwp, for_preview, lwp_days_corrected)
            if not for_preview:
                self._set_custom_paid_leaves()
            return result

        (
            weekly_off_on_attendance,
            override_absent_on_holiday,
            mark_absent_on_public_holiday,
            current_month_joining,
            mark_ph_on_basic,
            salary_structure,
        ) = ssa

        if not cint(weekly_off_on_attendance):
            result = self.call_super_working_days(lwp, for_preview, lwp_days_corrected)
            if not for_preview:
                self._set_custom_paid_leaves()
            return result

        override_absent_on_holiday = cint(override_absent_on_holiday or 0)
        mark_absent_on_public_holiday = cint(mark_absent_on_public_holiday or 0)
        mark_ph_on_basic = cint(mark_ph_on_basic or 0)

        if for_preview:
            total_days = (end_date - start_date).days + 1
            self.total_working_days = total_days
            self.payment_days = total_days
            self.absent_days = 0
            self.leave_without_pay = 0
            return

        payroll_settings = self._get_payroll_settings()
        daily_wages_fraction_for_half_day = (
            flt(payroll_settings.daily_wages_fraction_for_half_day) or 0.5
        )
        consider_unmarked_as = payroll_settings.consider_unmarked_attendance_as

        period_start = max(start_date, joining_date) if joining_date else start_date
        period_end = min(end_date, relieving_date) if relieving_date else end_date

        if period_end < period_start:
            total_working_days = 0
        elif self._is_current_month_joining(
            start_date, end_date, joining_date, current_month_joining
        ) or self._is_current_month_relieving(start_date, end_date, relieving_date):
            total_working_days = (end_date - start_date).days + 1
        else:
            total_working_days = (period_end - period_start).days + 1

        holidays = set(get_employee_holidays(self.employee, start_date, end_date))

        holiday_list_name = get_employee_holiday_list_name(self.employee, period_start, period_end)
        pph_holiday_dates = set()

        if holiday_list_name:
            raw = frappe.db.get_all(
                "Holiday",
                filters={
                    "parent": holiday_list_name,
                    "holiday_date": ["between", [period_start, period_end]],
                },
                fields=["holiday_date", "weekly_off"],
            )
            pph_holiday_dates = {getdate(row.holiday_date) for row in raw if not row.weekly_off}
            holidays |= pph_holiday_dates | {
                getdate(row.holiday_date) for row in raw if row.weekly_off
            }

        attendance_rows = frappe.get_all(
            "Attendance",
            filters={
                "employee": self.employee,
                "attendance_date": ["between", [period_start, period_end]],
                "docstatus": 1,
            },
            fields=["attendance_date", "status", "leave_type", "half_day_status"],
        )
        attendance_by_date = {getdate(row.attendance_date): row for row in attendance_rows}

        # When current-month joiners/relievers use the full payroll month as working
        # days, days outside the employment period must still reduce payment days.
        is_join_month = self._is_current_month_joining(
            start_date, end_date, joining_date, current_month_joining
        )
        is_relieve_month = self._is_current_month_relieving(
            start_date, end_date, relieving_date
        )
        attendance_count_start = start_date if is_join_month else period_start
        attendance_count_end = end_date if is_relieve_month else period_end

        # Cancelled attendance is not a valid day. Its status (Present, Absent,
        # Leave, Half Day, Weekly Off, or anything else) must not land in absent,
        # unmarked, payment, leave, or holiday counts. A submitted attendance on
        # the same date still counts.
        cancelled_only_dates = {
            getdate(attendance_date)
            for attendance_date in frappe.get_all(
                "Attendance",
                filters={
                    "employee": self.employee,
                    "attendance_date": ["between", [attendance_count_start, attendance_count_end]],
                    "docstatus": 2,
                },
                pluck="attendance_date",
            )
        } - set(attendance_by_date)

        # PH on Basic: public holidays with no submitted attendance.
        # A cancelled attendance on that holiday is not a valid record, and it is
        # not added here either.
        ph_on_basic = 0

        if mark_ph_on_basic:
            ph_on_basic = sum(
                1
                for holiday_date in pph_holiday_dates
                if holiday_date not in attendance_by_date
                and holiday_date not in cancelled_only_dates
            )

        self.custom_ph_on_basic = ph_on_basic
        


















        absent_days = 0
        unmarked_days = 0
        ignored_cancelled_days = 0
        current_date = attendance_count_start
        while current_date <= attendance_count_end:
            is_holiday = current_date in holidays
            row = attendance_by_date.get(current_date)
            status = row.status if row else None

            if status == "Absent":
                if (
                    mark_absent_on_public_holiday
                    and current_date in pph_holiday_dates
                ):
                    absent_days += 1
                elif override_absent_on_holiday or not is_holiday:
                    absent_days += 1
            elif status is None:
                # After relieving (full-month TWD): always unpaid, including holidays.
                if is_relieve_month and current_date > period_end:
                    unmarked_days += 1
                    absent_days += 1
                elif current_date in cancelled_only_dates:
                    ignored_cancelled_days += 1
                elif not is_holiday:
                    unmarked_days += 1
                    if consider_unmarked_as == "Absent":
                        absent_days += 1

            current_date += timedelta(days=1)

        Attendance = frappe.qb.DocType("Attendance")
        half_day_query = (
            frappe.qb.from_(Attendance)
            .select(Count("*"))
            .where(
                (Attendance.employee == self.employee)
                & (Attendance.attendance_date.between(period_start, period_end))
                & (Attendance.docstatus == 1)
                & (Attendance.status == "Half Day")
                & (Attendance.half_day_status == "Absent")
            )
        )

        if not override_absent_on_holiday and holidays:
            half_day_query = half_day_query.where(Attendance.attendance_date.notin(list(holidays)))

        half_absent_days = half_day_query.run()[0][0]
        absent_days += half_absent_days * daily_wages_fraction_for_half_day

        self.custom_pph = sum(
            1
            for date, row in attendance_by_date.items()
            if date in pph_holiday_dates and row.status in ("Present", "Half Day")
        )
        self.custom_public_holiday = len(pph_holiday_dates)
        
        # Public Holidays:
        if mark_absent_on_public_holiday:
            self.custom_public_holiday = sum(
                1
                for holiday_date in pph_holiday_dates
                if holiday_date not in attendance_by_date
                or attendance_by_date[holiday_date].status == "Holiday"
            )
        else:
            self.custom_public_holiday = len(pph_holiday_dates)

        # Weekly off on Holiday
        self.custom_weekly_off_on_holiday = sum(
            1
            for date, row in attendance_by_date.items()
            if date in pph_holiday_dates and row.status == "Weekly Off"
        )
        
        
        
        
        self._set_custom_paid_leaves(
            period_start, period_end, daily_wages_fraction_for_half_day
        )

        actual_lwp = self._calculate_actual_lwp(payroll_settings, holidays, period_start, period_end)

        if not lwp:
            lwp = actual_lwp
        elif flt(lwp) != flt(actual_lwp):
            frappe.msgprint(
                _("Leave Without Pay does not match with approved {} records").format(
                    payroll_settings.payroll_based_on
                )
            )
        
        # Calculate employee weekly off days based on Employee Weekly Off Master
        
        weekly_off_records = frappe.get_all(
            "Employee Weekly Off Master",
            filters={
                "employee": self.employee,
                "company": self.company,
                "branch": self.branch,
                "from_date": ["<=", end_date],
                
            },
            fields=["from_date", "to_date", "weekly_off_day"],
            order_by="from_date asc",
        )
        
        week_map = {
            "Monday": 0,
            "Tuesday": 1,
            "Wednesday": 2,
            "Thursday": 3,
            "Friday": 4,
            "Saturday": 5,
            "Sunday": 6,	
        }

            
        weekly_off_count = 0
        for row in weekly_off_records:

            # Effective period start
            effective_start = max(start_date, getdate(row.from_date))

            # Effective period end
            if row.to_date:
                effective_end = min(end_date, getdate(row.to_date))
            else:
                effective_end = end_date

            # Skip invalid range
            if effective_start > effective_end:
                continue

            weekly_off_index = week_map.get(row.weekly_off_day)

            current_date = effective_start


            while current_date <= effective_end:
                if current_date.weekday() == weekly_off_index:
                    weekly_off_count += 1
                current_date += timedelta(days=1)

        self.custom_employee_weekly_off_days = weekly_off_count
         
        self.total_working_days = total_working_days
        self.absent_days = max(0, absent_days)
        self.unmarked_days = max(0, unmarked_days)
        self.leave_without_pay = flt(lwp)

        is_worker = self._is_worker_structure(salary_structure)

        payable_days = self._count_payable_attendance_days(
            attendance_by_date,
            period_start,
            period_end,
            holidays,
            consider_unmarked_as,
            daily_wages_fraction_for_half_day,
            is_staff=not is_worker,
            national_holiday_dates=pph_holiday_dates,
            cancelled_only_dates=cancelled_only_dates,
        )

        if is_worker:
            self.payment_days = max(
                0,
                flt(self.total_working_days)
                - flt(self.absent_days)
                - flt(self.leave_without_pay)
                - flt(self.custom_ph_on_basic)
                - flt(ignored_cancelled_days),
            )
        else:
            self.payment_days = max(0, flt(payable_days)- flt(self.custom_ph_on_basic))
            
        if HRMS_VERSION.major >= 16 and lwp_days_corrected and lwp_days_corrected > 0:
            try:
                from hrms.payroll.doctype.salary_slip.salary_slip import verify_lwp_days_corrected

                if verify_lwp_days_corrected(
                    self.employee,
                    self.start_date,
                    self.end_date,
                    lwp_days_corrected,
                ):
                    self.payment_days += lwp_days_corrected
            except ImportError:
                pass
        # Final override when no Attendance is available
        self._set_days_zero_if_no_attendance(attendance_rows)


@frappe.whitelist()
def recalculate_salary_slips(names):
    """Recalculate selected draft Salary Slips from the list view."""
    if isinstance(names, str):
        names = frappe.parse_json(names)
    names = [name for name in (names or []) if name]
    if not names:
        frappe.throw(_("Select at least one Salary Slip."))

    frappe.has_permission("Salary Slip", "write", throw=True)

    updated = []
    skipped = []
    failed = []
    total = len(names)

    for index, name in enumerate(names, start=1):
        frappe.publish_progress(
            index * 100 / total,
            title=_("Recalculating Salary Slips"),
            description=name,
        )
        try:
            doc = frappe.get_doc("Salary Slip", name)
            if doc.docstatus != 0:
                skipped.append(name)
                continue
            doc.check_permission("write")
            doc.recalculate_salary_slip()
            updated.append(name)
            frappe.db.commit()
        except Exception:
            frappe.db.rollback()
            frappe.log_error(title=f"Salary Slip recalculate failed: {name}")
            failed.append(name)

    if failed:
        frappe.msgprint(
            _("Could not recalculate: {0}").format(", ".join(failed)),
            title=_("Recalculate"),
            indicator="red",
        )

    return {"updated": updated, "skipped": skipped, "failed": failed}








PRINT_FORMAT_MAP = {
    "HEAD OFFICE": "Head Office",
    "Dolvi Staff": "Dolvi Staff",
    "Dolvi Worker": "Dolvi Worker",
    "Rudrapur Staff": "Rudrapur Staff",
    "Rudrapur Worker": "Rudrapur Worker",
    "Angul Staff": "Angul Staff",
    "Angul Worker": "Angul Worker",
    "Bokaro Staff": "Bokaro Staff",
    "Bokaro Worker": "Bokaro Worker",
    "JAMSHEDPUR STAFF": "Jamshedpur Staff",
    "Jamshedpur Worker": "Jamshedpur Worker",
    "Vedanta Jharsuguda P2 Staff": "Vedanta Jharsuguda P2 Staff",
    "Vedanta Jharsuguda P2_Worker": "Vedanta Jharsuguda P2 Worker",
}


@frappe.whitelist()
def enqueue_salary_slips_zip(slip_names, job_token=None):
    if isinstance(slip_names, str):
        slip_names = json.loads(slip_names)

    if not slip_names:
        frappe.throw("Please select at least one Salary Slip.")

    frappe.enqueue(
        "vaaman_hr.overrides.salary_slip.generate_salary_slips_zip",
        queue="long",
        timeout=1500,
        slip_names=slip_names,
        user=frappe.session.user,
        job_token=job_token,
    )
    return {"status": "queued", "count": len(slip_names)}


def generate_salary_slips_zip(slip_names, user, job_token=None):
    frappe.set_user(user)
    zip_buffer = io.BytesIO()
    missing_formats = []
    failed_slips = []
    pdf_count = 0

    slips = frappe.get_all(
        "Salary Slip",
        filters={"name": ["in", slip_names]},
        fields=["name", "salary_structure"],
    )

    with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for slip in slips:
            pf = PRINT_FORMAT_MAP.get(slip.salary_structure)
            if not pf:
                missing_formats.append(slip.name)
                continue

            try:
                pdf_bytes = frappe.get_print(
                    doctype="Salary Slip",
                    name=slip.name,
                    print_format=pf,
                    as_pdf=True,
                    letterhead="Vaaman Engineers",
                    no_letterhead=0,
                )
                clean_name = slip.name.replace("/", "-") + ".pdf"
                zf.writestr(clean_name, pdf_bytes)
                pdf_count += 1
            except Exception:
                frappe.log_error(
                    title=f"Salary Slip PDF Failed: {slip.name}",
                    message=frappe.get_traceback(),
                )
                failed_slips.append(slip.name)

    if pdf_count == 0:
        frappe.publish_realtime(
            "salary_slip_zip_ready",
            {
                "job_token": job_token,
                "message": "No Salary Slips could be generated. Check Error Log for details.",
                "title": "Download Failed",
                "indicator": "red",
            },
            user=user,
        )
        return

    timestamp = now_datetime().strftime("%Y%m%d_%H%M%S")
    file_doc = frappe.get_doc({
        "doctype": "File",
        "file_name": f"Salary_Slips_{timestamp}.zip",
        "is_private": 1,
        "content": zip_buffer.getvalue(),
    }).insert(ignore_permissions=True)
    frappe.db.commit()

    msg = f'<b>{pdf_count}</b> salary slip(s) are ready.<br><br>'
    msg += f'<a class="btn btn-primary btn-sm" href="{file_doc.file_url}" download>Download ZIP</a>'

    if missing_formats:
        msg += f'<br><br><b>Missing Print Format:</b> {", ".join(missing_formats)}'
    if failed_slips:
        msg += f'<br><br><b>Failed:</b> {", ".join(failed_slips)}'

    frappe.publish_realtime(
        "salary_slip_zip_ready",
        {
            "job_token": job_token,
            "message": msg,
            "title": "Salary Slips Ready",
            "indicator": "green" if not failed_slips else "orange",
        },
        user=user,
    )
