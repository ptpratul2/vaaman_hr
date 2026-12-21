import frappe


def execute(filters=None):
    columns = [
        {"label": "Employee", "fieldname": "employee", "fieldtype": "Link", "options": "Employee", "width": 120},
        {"label": "Employee Name", "fieldname": "employee_name", "fieldtype": "Data", "width": 150},
        {"label": "Late Entries", "fieldname": "late_entries", "fieldtype": "Int", "width": 100},
        {"label": "Early Exits", "fieldname": "early_exits", "fieldtype": "Int", "width": 100},
        {"label": "Total Occasions (Late+Early)", "fieldname": "total_occasions", "fieldtype": "Int", "width": 160},
        {"label": "Excess (Above 3)", "fieldname": "converted", "fieldtype": "Int", "width": 120},
    ]

    filters = frappe._dict(filters or {})
    from_date = filters.get("from_date")
    to_date = filters.get("to_date")

    employee_filters = {"status": "Active"}
    if filters.get("company"):
        employee_filters["company"] = filters.company
    if filters.get("branch"):
        employee_filters["branch"] = filters.branch
    if filters.get("employee"):
        employee_filters["name"] = filters.employee

    employees = frappe.get_all(
        "Employee",
        filters=employee_filters,
        fields=["name", "employee_name"],
    )
    if not employees:
        return columns, []

    logs = frappe.db.sql(
        """
        SELECT employee, late_entry, early_exit
        FROM `tabAttendance`
        WHERE docstatus = 1
          AND employee IN %(employees)s
          AND attendance_date BETWEEN %(from_date)s AND %(to_date)s
          AND status = 'Present'
        """,
        {
            "employees": [emp.name for emp in employees],
            "from_date": from_date,
            "to_date": to_date,
        },
        as_dict=True,
    )

    by_employee = {}
    for log in logs:
        by_employee.setdefault(log.employee, []).append(log)

    data = []
    for emp in employees:
        emp_logs = by_employee.get(emp.name, [])
        late = sum(1 for log in emp_logs if log.late_entry)
        early = sum(1 for log in emp_logs if log.early_exit)
        # Combined max 3: same day with both flags counts once
        total_occasions = sum(1 for log in emp_logs if log.late_entry or log.early_exit)
        converted = max(0, total_occasions - 3)

        data.append(
            {
                "employee": emp.name,
                "employee_name": emp.employee_name,
                "late_entries": late,
                "early_exits": early,
                "total_occasions": total_occasions,
                "converted": converted,
            }
        )

    return columns, data
