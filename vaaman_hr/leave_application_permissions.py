import frappe

from vaaman_hr.attendance_request_permissions import is_exempt


def _same_user(value, user):
    return bool(value and user and value.casefold() == user.casefold())


def leave_allowed(employee, doc_leave_approver=None, user=None):
    """A Leave Application is allowed if the user is the employee's Leave Approver,
    the leave's own leave_approver, or the employee themself."""
    user = user or frappe.session.user
    if is_exempt(user):
        return True
    if user == "Guest":
        return False
    if _same_user(doc_leave_approver, user):
        return True
    if not employee or not isinstance(employee, str):
        return False
    e = frappe.db.get_value("Employee", employee, ["user_id", "leave_approver"], as_dict=True)
    if not e:
        return False
    return _same_user(e.user_id, user) or _same_user(e.leave_approver, user)


def allowed_employees(user=None):
    """Employees whose Leave Approver is the user, plus the user's own employee.
    Returns None for exempt users (no restriction)."""
    user = user or frappe.session.user
    if is_exempt(user):
        return None
    if user == "Guest":
        return []
    return frappe.get_all(
        "Employee",
        or_filters={"leave_approver": user, "user_id": user},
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
    doc_approver = doc.get("leave_approver") if hasattr(doc, "get") else None

    # Check the stored values as well, because saving uses the document sent by the client.
    name = doc.get("name") if hasattr(doc, "get") else None
    if name:
        if not isinstance(name, (str, int)):
            return False
        previous = frappe.db.get_value(
            "Leave Application", name, ["employee", "leave_approver"], as_dict=True
        )
        if previous and previous.employee:
            if not leave_allowed(previous.employee, previous.leave_approver, user):
                return False
            if not employee:
                return False
            if previous.employee == employee and (previous.leave_approver or "") == (doc_approver or ""):
                return True

    if not employee:
        # new/unsaved doc without employee yet: let normal role perms decide
        return True
    return bool(leave_allowed(employee, doc_approver, user))
