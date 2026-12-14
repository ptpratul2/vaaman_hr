import gzip

import frappe
from frappe import _
from frappe.core.doctype.prepared_report.prepared_report import PreparedReport
from frappe.desk.form.load import get_attachments


class CustomPreparedReport(PreparedReport):
	def get_prepared_data(self, with_file_name=False):
		attachments = get_attachments(self.doctype, self.name)
		if not attachments:
			frappe.throw(_("No attachment found for the prepared report"), title=_("Attachment Not Found"))

		attachment = None
		for file in attachments or []:
			if file.file_url.endswith(".gz"):
				attachment = file
				break

		attached_file = frappe.get_doc("File", attachment.name)
		# Gzip is binary. File.get_content() tries text encodings, and
		# windows-1252 accepts these bytes, so decompress then receives a str.
		compressed_content = attached_file.get_content(encodings=[])

		if with_file_name:
			return (gzip.decompress(compressed_content), attachment.file_name)
		return gzip.decompress(compressed_content)
