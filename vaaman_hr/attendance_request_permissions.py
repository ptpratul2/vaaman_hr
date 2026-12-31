import frappe

EXEMPT_ROLES = {
    "System Manager",
    "HO HR Manager",
    "HO HR User",
    "HR Manager",
    "HR User",
    "Site HR Manager",
    "Site HR User",
}


def is_exempt(user=None):
    user = user or frappe.session.user
    return user == "Administrator" or bool(EXEMPT_ROLES.intersection(frappe.get_roles(user)))


def employee_allowed(employee, user=None):
    user = user or frappe.session.user
    if is_exempt(user):
        return True
    if user == "Guest" or not employee or not isinstance(employee, str):
        return False
    e = frappe.db.get_value(
        "Employee",
        employee,
        ["user_id", "leave_approver", "shift_request_approver"],
        as_dict=True,
    )
    if not e:
        return False
    current = user.casefold()
    return any(
        value and value.casefold() == current
        for value in (e.user_id, e.leave_approver, e.shift_request_approver)
    )


def allowed_employees(user=None):
    user = user or frappe.session.user
    if is_exempt(user):
        return None
    return frappe.get_all(
        "Employee",
        or_filters={"leave_approver": user, "shift_request_approver": user, "user_id": user},
        pluck="name",
    )


def has_permission(doc, ptype=None, user=None, debug=False):
    # Frappe treats True as "defer to role permissions"; False denies access.
    # None would also deny access in Frappe 16, so always return a boolean.
    user = user or frappe.session.user
    if is_exempt(user):
        return True
    if user == "Guest":
        return False
    employee = doc.get("employee") if hasattr(doc, "get") else None

    # Check the stored employee as well, because saving uses the document sent by the client.
    name = doc.get("name") if hasattr(doc, "get") else None
    if name:
        if not isinstance(name, (str, int)):
            return False
        previous_employee = frappe.db.get_value("Attendance Request", name, "employee")
        if previous_employee:
            if not employee_allowed(previous_employee, user):
                return False
            if not employee:
                return False
            if previous_employee == employee:
                return True

    if not employee:
        # new/unsaved doc without employee yet: let normal role perms decide
        return True
    return bool(employee_allowed(employee, user))
