# Copyright (c) 2026, Asante Solutions and contributors
# For license information, please see license.txt

"""A mark changed after it was approved, and why.

Remarking is not a step in the sequence — it can happen at any point once marks
are out — so it is its own document rather than a state on the sheet. Submitting
one applies the new mark and records what the old one was, who asked, who
approved, and on what grounds.

It writes to whichever record holds the mark: an approved Course Mark Sheet
where the course has one, otherwise the Assessment Result. The reader resolves
those two the same way, so a re-mark lands wherever the mark is actually read
from.

Cancelling puts the old mark back on the record it was applied to. Nothing else
needs undoing: the semester and final marks are worked out from the marks every
time they are read, and the report's Remarking date comes from
`has_remark_changes`, which only counts submitted changes.
"""

from collections import namedtuple

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt, now_datetime

from education_extension.education_extension.doctype.course_mark_sheet.course_mark_sheet import (
	ABSENT,
	MARKED,
	MODERATION_FLAT,
	MODERATION_LINEAR,
	NOT_MARKED,
	moderated_value,
	parse_mark,
)

# Where a mark lives and what it holds. A tuple first, so callers that read it
# by position (`found[1]` is the record, `found[2]` the score) still work.
Mark = namedtuple("Mark", "doctype name score sheet status maximum")


class MarkChange(Document):
	def validate(self):
		if not self.requested_by:
			self.requested_by = self.owner or frappe.session.user
		self.validate_there_is_a_mark_to_change()
		self.validate_new_score()

	def before_submit(self):
		self.approved_by = frappe.session.user
		self.apply()

	def before_cancel(self):
		self.validate_nothing_has_changed_it_since()

	def on_cancel(self):
		"""Put the mark back the way it was before this change."""
		if not self.applied_to_name:
			return
		status, score = self.previous_mark()
		if self.applied_to_doctype == "Course Mark Sheet Entry":
			sheet = frappe.db.get_value("Course Mark Sheet Entry", self.applied_to_name, "parent")
			self._write_sheet_entry(self.applied_to_name, sheet, status, score, self._undo_note())
		else:
			self._write_assessment_result(self.applied_to_name, score, self._undo_note())

	def validate_new_score(self):
		"""The new score has to be a mark the record could hold.

		Read the way the entry grid reads a typed mark, against that mark's own
		maximum: the scheme weights an assessment but says nothing of what it is
		out of, which is set on the sheet entry (or the Assessment Result).
		Absent only where the mark is on a sheet, since an Assessment Result has
		no way to say a student was absent.
		"""
		mark = self.find_mark()
		parsed = parse_mark(self.new_score, mark.maximum)
		if not parsed or parsed["status"] == NOT_MARKED:
			frappe.throw(
				_("{0} is not a possible mark for {1}: it must be from 0 to {2}{3}.").format(
					frappe.bold(self.new_score),
					frappe.bold(self.assessment_group),
					f"{flt(mark.maximum):g}",
					_(", or a for absent") if mark.doctype == "Course Mark Sheet Entry" else "",
				)
			)
		if parsed["status"] == ABSENT and mark.doctype != "Course Mark Sheet Entry":
			frappe.throw(
				_(
					"{0} can only be recorded absent on a mark sheet, and this mark is on an Assessment Result."
				).format(frappe.bold(self.student))
			)
		# Stored as it will be read back: "Absent", or the number without a
		# trailing ".0", so the audit note and the list view say what was meant.
		self.new_score = ABSENT if parsed["status"] == ABSENT else f"{parsed['raw_score']:g}"

	def new_mark(self):
		"""(status, score) this change writes."""
		if parse_mark(self.new_score, float("inf"))["status"] == ABSENT:
			return ABSENT, 0
		return MARKED, flt(self.new_score)

	def previous_mark(self):
		"""(status, score) that stood before this change.

		A change submitted before `previous_status` existed did not record it.
		Every one of those wrote a mark over a mark, unless what it replaced was
		an absence, which it stored as 0 -- so a score above 0 was a mark, and a 0
		cannot be told apart and is refused rather than guessed.
		"""
		if self.previous_status:
			status = self.previous_status
		elif flt(self.previous_score) > 0:
			status = MARKED
		else:
			frappe.throw(
				_(
					"{0} was submitted before the previous status was recorded, and its previous score of 0 could have been a mark or an absence. Correct the mark with a new Mark Change instead."
				).format(self.name)
			)
		return status, (flt(self.previous_score) if status == MARKED else 0)

	def validate_nothing_has_changed_it_since(self):
		"""Only undo a change that is still the one standing.

		Restoring the old mark over a later change would put back a figure that
		was itself corrected. A later change, or the mark being edited some other
		way, has to be undone first -- in the order they were made.
		"""
		if not self.applied_to_name:
			return
		status, score = self.new_mark()
		if self.applied_to_doctype == "Course Mark Sheet Entry":
			current = frappe.db.get_value(
				"Course Mark Sheet Entry", self.applied_to_name, ["status", "raw_score"], as_dict=True
			)
			standing = (
				current and current.status == status and (status != MARKED or flt(current.raw_score) == score)
			)
			shown = current and (
				current.status if current.status != MARKED else f"{flt(current.raw_score):g}"
			)
		else:
			current = frappe.db.get_value("Assessment Result", self.applied_to_name, "total_score")
			standing = current is not None and flt(current) == score
			shown = current is not None and f"{flt(current):g}"
		if standing:
			return

		later = frappe.get_all(
			"Mark Change",
			filters={
				"applied_to_name": self.applied_to_name,
				"docstatus": 1,
				"name": ["!=", self.name],
				"applied_on": [">", self.applied_on],
			},
			pluck="name",
			order_by="applied_on desc",
		)
		frappe.throw(
			_(
				"{0} for {1} is now {2}, not the {3} this change set, so cancelling it would put back a stale mark."
			).format(frappe.bold(self.assessment_group), frappe.bold(self.student), shown, self.new_score)
			+ " "
			+ (
				_("Cancel {0} first.").format(", ".join(frappe.bold(n) for n in later))
				if later
				else _("It has been changed since without a Mark Change.")
			)
		)

	def validate_there_is_a_mark_to_change(self):
		if not self.find_mark():
			frappe.throw(
				_("{0} has no {1} mark for {2} in {3} to change.").format(
					frappe.bold(self.student),
					frappe.bold(self.assessment_group),
					frappe.bold(self.course),
					frappe.bold(self.academic_term),
				)
			)

	def find_mark(self):
		"""Where this mark lives, as a `Mark`: (doctype, name, current score,
		sheet, status, maximum).

		The sheet is looked at first, because a course with an approved sheet is
		read from it and changing the Assessment Result instead would change
		nothing anybody sees.
		"""
		from education_extension.education_extension.marking import sitting_of

		# What this change is for, normalised the way a mark is. An aegrotat paper
		# can be named either way round — "AEGRO Theory Exam" carrying no sitting,
		# which is what the standard Assessment Result form produces because
		# nothing on it prompts for one, or "Theory Exam" with the sitting set —
		# and both have to find the same mark.
		group, sitting = sitting_of({"assessment_group": self.assessment_group, "sitting": self.sitting})

		entry = frappe.db.sql(
			"""
			select entry.name, entry.raw_score, entry.status, entry.maximum_score,
			       sheet.name as sheet
			from `tabCourse Mark Sheet Entry` entry
			join `tabCourse Mark Sheet` sheet on sheet.name = entry.parent
			where sheet.docstatus = 1
			  and sheet.course = %(course)s
			  and sheet.academic_term = %(academic_term)s
			  and sheet.sitting = %(sitting)s
			  and entry.student = %(student)s
			  and entry.assessment_group = %(assessment_group)s
			limit 1
			""",
			{
				"course": self.course,
				"academic_term": self.academic_term,
				"student": self.student,
				"sitting": sitting,
				"assessment_group": group,
			},
			as_dict=True,
		)
		if entry:
			entry = entry[0]
			return Mark(
				"Course Mark Sheet Entry",
				entry.name,
				entry.raw_score,
				entry.sheet,
				entry.status,
				entry.maximum_score or 100,
			)

		# Resolved rather than filtered. A result's sitting lives in
		# `custom_sitting` where it is set and in the assessment group's name
		# where it is not, so no single filter finds both — and filtering on
		# neither, which is what this did, rewrote whichever row the database
		# happened to return first. An aegrotat re-mark landed on the main paper,
		# and `previous_score`, the audit comment and `applied_to_name` all
		# recorded the wrong one.
		#
		# `sitting_of` is the readers' own function, so a re-mark lands on the
		# mark the reports are actually reading.
		for result in frappe.get_all(
			"Assessment Result",
			fields=[
				"name",
				"total_score",
				"maximum_score",
				"assessment_group",
				"custom_sitting as sitting",
			],
			filters={
				"student": self.student,
				"course": self.course,
				"academic_term": self.academic_term,
				"docstatus": 1,
			},
			# Deterministic, and the newest wins where a sitting somehow has two:
			# an amended result supersedes the one it was amended from.
			order_by="creation desc",
		):
			if sitting_of(result) == (group, sitting):
				return Mark(
					"Assessment Result",
					result.name,
					result.total_score,
					None,
					MARKED,
					result.maximum_score or 100,
				)

		return None

	def apply(self):
		mark = self.find_mark()

		self.previous_score = mark.score
		self.previous_status = mark.status
		self.applied_on = now_datetime()
		self.applied_to_doctype = mark.doctype
		self.applied_to_name = mark.name

		status, score = self.new_mark()
		if mark.doctype == "Course Mark Sheet Entry":
			self._write_sheet_entry(mark.name, mark.sheet, status, score, self._note())
		else:
			self._write_assessment_result(mark.name, score, self._note())

	def _write_assessment_result(self, name, score, note):
		"""Write a score, and everything Assessment Result derives from it.

		`grade` and the `details` rows are normally recomputed by
		`AssessmentResult.validate`, which cannot run here: the document is
		submitted and no field on it allows editing after submission, so the
		write has to go around the controller. Setting the score alone left the
		record contradicting itself — a pass mark beside a fail grade, and a
		breakdown still summing to the old total.
		"""
		from education.education.api import get_grade

		result = frappe.get_doc("Assessment Result", name)
		maximum = result.maximum_score or 100
		grade = get_grade(result.grading_scale, (flt(score) / maximum) * 100)

		frappe.db.set_value("Assessment Result", name, {"total_score": score, "grade": grade})

		# The breakdown is per criterion and this change names an assessment, so
		# it can only be attributed when there is one row to attribute it to.
		# Where there is more than one, the rows are left alone and the note says
		# so rather than the sums quietly disagreeing with no record of why.
		reconciled = len(result.details) == 1
		if reconciled:
			row = result.details[0]
			row_maximum = row.maximum_score or maximum
			frappe.db.set_value(
				"Assessment Result Detail",
				row.name,
				{
					"score": score,
					"grade": get_grade(result.grading_scale, (flt(score) / row_maximum) * 100),
				},
				update_modified=False,
			)

		if not reconciled and result.details:
			note += " " + _(
				"The per-criterion breakdown was left as it was, since this change names an assessment rather than one of its {0} criteria."
			).format(len(result.details))

		result.add_comment("Comment", note)

	def _write_sheet_entry(self, name, sheet_name, status, score, note):
		"""Write a mark onto an approved sheet's entry the way the sheet holds one.

		As `CourseMarkSheet.validate_entries` would leave it: a mark that is not
		Marked carries no score, moderated or raw. The semester and final marks
		need no writing -- they are worked out from the entries when read.
		"""
		sheet = frappe.get_doc("Course Mark Sheet", sheet_name)
		updates = {"status": status, "raw_score": score if status == MARKED else 0}

		# A sheet that was moderated keeps being moderated: the cohort adjustment
		# was approved on its own terms and applies to the new mark too.
		if sheet.moderation_method in (MODERATION_LINEAR, MODERATION_FLAT):
			entry = next(row for row in sheet.entries if row.name == name)
			updates["moderated_score"] = (
				moderated_value(
					score, entry.maximum_score or 100, sheet.moderation_method, sheet.moderation_value
				)
				if status == MARKED
				else 0
			)

		frappe.db.set_value("Course Mark Sheet Entry", name, updates, update_modified=False)
		sheet.add_comment("Comment", note)

	def _previous_shown(self):
		if self.previous_status and self.previous_status != MARKED:
			return self.previous_status
		return f"{flt(self.previous_score):g}"

	def _note(self):
		return _("{0}: {1} changed from {2} to {3} for {4}. {5}").format(
			self.name,
			self.assessment_group,
			self._previous_shown(),
			self.new_score,
			self.student,
			self.reason,
		)

	def _undo_note(self):
		return _("{0} cancelled: {1} put back from {2} to {3} for {4}.").format(
			self.name,
			self.assessment_group,
			self.new_score,
			self._previous_shown(),
			self.student,
		)


def has_remark_changes(student, academic_term):
	"""Whether anything was marked again for this student in this term.

	What puts a report onto the Remarking issue date.
	"""
	return bool(
		frappe.get_all(
			"Mark Change",
			filters={"student": student, "academic_term": academic_term, "docstatus": 1},
			limit=1,
		)
	)
