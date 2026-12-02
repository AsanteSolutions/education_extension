# Copyright (c) 2026, Asante Solutions and contributors
# For license information, please see license.txt

import re

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt, formatdate, get_fullname, now_datetime, nowdate

from education_extension.education_extension.doctype.student_progress_report.student_progress_report import (
	SUPP_GROUP as SUPPLEMENTARY_GROUP,
	round_half_up,
)

from education_extension.education_extension.doctype.course_mark_scheme.course_mark_scheme import (
	COURSEWORK,
	get_scheme,
)
from education_extension.education_extension.doctype.marking_settings.marking_settings import (
	order_students,
)

# The sittings a sheet can cover: the course as everyone sits it, and the two
# re-sittings. Taken from `marking`, which is where `sitting_of` decides what a
# mark counts towards -- a second spelling here is a second answer waiting to
# disagree with it. `NO_MARK` comes from there for the same reason: it is how a
# mark that cannot be worked out is written everywhere a student reads one.
from education_extension.education_extension.marking import (
	AEGROTAT,
	MAIN,
	NO_MARK,
	SPECIAL_DISPENSATION_CAP,
	SUPPLEMENTARY,
)

# The states the sheet moves through. Defined here as well as in the Workflow so
# the controller can reason about them without reading the workflow back.
AWAITING_ENTRY = "Awaiting Entry"
IN_ENTRY = "In Entry"
SUBMITTED_FOR_CHECKING = "Submitted for Checking"
CHECKED = "Checked"
MODERATED = "Moderated"
APPROVED = "Approved"
RELEASED = "Released"

# Marks may only be touched while the sheet is with the lecturer. Everything
# after that is a review of a fixed set of marks, which is the point of the
# checking step.
ENTRY_STATES = (AWAITING_ENTRY, IN_ENTRY)

# Who may adjust a cohort. The workflow names a role per state, but `allow_edit`
# is enforced in the browser and nowhere else — Frappe's own workflow validation
# checks transitions, never the editing role — so it decorates the form without
# guarding the endpoint. An Instructor holds write on this doctype, which is all
# `run_doc_method` asks for.
MODERATION_ROLES = ("Academics User", "Education Manager", "System Manager")

# Moderation adjusts a cohort after checking. The raw score is never overwritten.
MODERATION_NONE = "None"
MODERATION_LINEAR = "Linear Scale"
MODERATION_FLAT = "Flat Adjustment"

# A Float cannot hold "not marked yet" — Frappe stores it as 0, which is also a
# real mark — so the distinction between unmarked, marked and absent is explicit.
NOT_MARKED = "Not Marked"
MARKED = "Marked"
ABSENT = "Absent"

# Who is entitled to a re-sitting: QA says so with a comment. Being absent is
# not enough on its own — an aegrotat needs documentation, and it is QA who has
# seen it.
SUPPLEMENTARY_COMMENT = "SUPP"
AEGROTAT_COMMENT = "AEGRO"

# What an addendum takes from the sheet it adds to: everything that decides
# which students belong and what their marks come to.
ADDENDUM_COPIES = (
	"course",
	"academic_year",
	"academic_term",
	"sitting",
	"student_group",
	"mark_scheme",
	"special_dispensation",
)

def entry_key(student, assessment_group):
	"""Identifies a cell on the sheet.

	As strings, always. A student id that looks like a number arrives from the
	browser as one — jQuery reads data-student="20990549" as 20990549 — and a key
	built from the raw values would miss the row it belongs to. The cell would
	then be dropped as one the sheet does not have, which is a save that saves
	nothing and says it worked.
	"""
	return (str(student), str(assessment_group))


def _mark_of(entry):
	"""What a cell holds, for telling whether a save changed it.

	The score only counts where there is a mark: an absent or unmarked cell is
	saved with zero, and one carrying an older stray score is not a different
	mark for losing it.
	"""
	return (entry.status, flt(entry.raw_score) if entry.status == MARKED else None)


def moderated_value(raw_score, maximum, method, value):
	"""A moderated mark, held inside the possible range.

	Scaling can push a strong mark past the maximum and a flat deduction can push
	a weak one below zero; neither is a mark anyone can be awarded.
	"""
	moderated = raw_score * value if method == MODERATION_LINEAR else raw_score + value
	return max(0, min(maximum, moderated))


# What the entry grid reads as "absent". The grid parses marks in the browser
# (`ABSENT_INPUT` and `parse_mark` in course_mark_sheet.js); this is the server's
# copy for a mark typed anywhere else, so the two must accept the same words.
ABSENT_INPUT = re.compile(r"^(a|abs|absent|-)$", re.IGNORECASE)


def parse_mark(value, maximum):
	"""A typed mark as the grid reads it: `{status, raw_score}`, or None where it
	is not a possible mark. Empty is not marked, an absent word is absent, and
	anything else must be a number from 0 to the maximum."""
	text = str(value if value is not None else "").strip()
	if not text:
		return {"status": NOT_MARKED, "raw_score": 0}
	if ABSENT_INPUT.match(text):
		return {"status": ABSENT, "raw_score": 0}
	try:
		score = float(text)
	except ValueError:
		return None
	if not (0 <= score <= maximum):
		return None
	return {"status": MARKED, "raw_score": score}


def _full_name(user):
	"""A person's name rather than the login that stands for them.

	A User link holds an email address, and an email address on a signature
	line is not who signed. Empty for a step nobody has taken yet.
	"""
	return get_fullname(user) if user else ""


class CourseMarkSheet(Document):
	def validate(self):
		self.validate_scheme()
		self.validate_no_duplicate_sheet()
		self.validate_entries()
		self.validate_marks_are_still_editable()
		self.validate_special_dispensation()
		self.validate_addendum()
		self.validate_each_student_is_on_one_sheet()

	def on_update(self):
		self.record_special_dispensation_change()

	def on_submit(self):
		self.record_addendum_on_the_original()

	def before_cancel(self):
		# An addendum links to the sheet it adds to, and Frappe would otherwise
		# refuse to cancel that sheet while the addendum stands -- forcing the
		# addendum's students to be cancelled too, and their marks typed again,
		# every time the original is corrected. The addendum stays the record
		# for its students; the original's amendment leaves them off.
		#
		# Set on the instance: Frappe reads it with `doc.get`, which does not
		# see a class attribute.
		self.ignore_linked_doctypes = ("Course Mark Sheet",)

	# -- addenda -------------------------------------------------------------
	#
	# A student left off a sheet that has since been approved has no marks for
	# the course, and the approved sheet cannot take them: its marks are fixed,
	# and cancelling it to amend takes every other student's result down until
	# the amendment is approved again. An addendum is a second sheet for the
	# same course, term and sitting that carries only the students missing from
	# the first. It goes through the same entry, checking and approval, and
	# every reader already gathers marks from every approved sheet for a course,
	# so once it is approved its students read exactly as if they had been on
	# the original all along.

	def validate_addendum(self):
		"""An addendum is the original sheet's course, marked the same way.

		Everything that decides what a mark comes to is the original's: the
		scheme, the cap, the sitting. A late student marked under different
		weightings from the rest of their class would have a result nobody else
		in it could have got.
		"""
		if not self.addendum_to:
			return

		original = frappe.db.get_value(
			"Course Mark Sheet",
			self.addendum_to,
			[*ADDENDUM_COPIES, "docstatus", "addendum_to"],
			as_dict=True,
		)
		if not original:
			frappe.throw(_("{0} is not a Course Mark Sheet.").format(frappe.bold(self.addendum_to)))
		if original.addendum_to:
			frappe.throw(
				_("{0} is itself an addendum. Add to {1}, the sheet it adds to.").format(
					frappe.bold(self.addendum_to), frappe.bold(original.addendum_to)
				)
			)
		# Only while this one is still being marked. An approved addendum stays
		# the record for its students whatever later happens to the original --
		# and an amendment of the original leaves them off, because they are on
		# a live sheet already.
		if self.docstatus == 0 and original.docstatus != 1:
			frappe.throw(
				_("{0} is not approved, so it is not closed to anyone: generate its entries again instead of adding to it.").format(
					frappe.bold(self.addendum_to)
				)
				if original.docstatus == 0
				else _("{0} has been cancelled. Its amendment takes these students, not an addendum.").format(
					frappe.bold(self.addendum_to)
				)
			)

		for fieldname in ADDENDUM_COPIES:
			if (self.get(fieldname) or None) != (original.get(fieldname) or None):
				frappe.throw(
					_("An addendum takes its {0} from {1}, which has {2}.").format(
						frappe.bold(self.meta.get_label(fieldname)),
						frappe.bold(self.addendum_to),
						frappe.bold(original.get(fieldname) or _("none")),
					)
				)

	def validate_each_student_is_on_one_sheet(self):
		"""A student's marks for a course and sitting live on one sheet.

		The readers add up every approved sheet for a course, so the same
		student on two of them would have both sets of marks counted. Nothing
		else stops it once a course can have an addendum.
		"""
		elsewhere = self.students_on_other_sheets({entry.student for entry in self.entries})
		if elsewhere:
			student, sheet = sorted(elsewhere.items())[0]
			frappe.throw(
				_("{0} already has marks for {1} on {2}. {3} student(s) on this sheet are on another one.").format(
					frappe.bold(student), frappe.bold(self.course), frappe.bold(sheet), len(elsewhere)
				)
			)

	def students_on_other_sheets(self, students=None):
		"""{student: sheet} for students on another live sheet for this course,
		term and sitting. Limited to `students` when given."""
		if students is not None and not students:
			return {}

		conditions = ""
		params = {
			"course": self.course,
			"academic_term": self.academic_term,
			"sitting": self.sitting,
			"name": self.name or "",
		}
		if students is not None:
			conditions = "and entry.student in %(students)s"
			params["students"] = tuple(students)

		return dict(
			frappe.db.sql(
				"""
				select entry.student, sheet.name
				from `tabCourse Mark Sheet Entry` entry
				join `tabCourse Mark Sheet` sheet on sheet.name = entry.parent
				where entry.parenttype = 'Course Mark Sheet'
				  and sheet.course = %(course)s
				  and sheet.academic_term = %(academic_term)s
				  and sheet.sitting = %(sitting)s
				  and sheet.docstatus < 2
				  and sheet.name != %(name)s
				  {conditions}
				""".format(conditions=conditions),
				params,
			)
		)

	def original_moderation(self):
		"""(method, value) of the sheet this one adds to."""
		method, value = frappe.db.get_value(
			"Course Mark Sheet", self.addendum_to, ["moderation_method", "moderation_value"]
		)
		if method not in (MODERATION_LINEAR, MODERATION_FLAT):
			return MODERATION_NONE, 0
		return method, flt(value)

	def validate_addendum_moderation(self):
		"""A late student is moderated with their class, or not at all.

		Moderation adjusts a cohort, and these students are part of the cohort
		the original sheet moderated. Checked at approval because moderation is
		taken off whenever a mark changes, so only here is it final.
		"""
		problem = self.addendum_moderation_problem(self.moderation_method, self.moderation_value)
		if problem:
			frappe.throw(problem)

	def addendum_moderation_problem(self, method, value):
		"""Why moderating by (method, value) would set these students apart
		from their class, or None where it would not."""
		if not self.addendum_to:
			return None

		wanted = self.original_moderation()
		have = (
			(method, flt(value)) if method in (MODERATION_LINEAR, MODERATION_FLAT) else (MODERATION_NONE, 0)
		)
		if have == wanted:
			return None

		if wanted[0] == MODERATION_NONE:
			return _(
				"{0} was approved without moderation, so this addendum is not moderated either."
			).format(frappe.bold(self.addendum_to))
		return _("{0} was moderated by {1} of {2}, and this addendum has to be moderated the same way.").format(
			frappe.bold(self.addendum_to), frappe.bold(wanted[0]), frappe.bold(f"{wanted[1]:g}")
		)

	def record_addendum_on_the_original(self):
		"""Say on the original sheet that some of its course's marks are elsewhere.

		Anyone reading the original would otherwise take it for the whole class.
		"""
		if not self.addendum_to:
			return
		students = sorted({entry.student for entry in self.entries})
		frappe.get_doc("Course Mark Sheet", self.addendum_to).add_comment(
			"Info",
			_("Addendum {0} approved: marks for {1} student(s) added: {2}.").format(
				self.name, len(students), ", ".join(students)
			),
		)

	def validate_special_dispensation(self):
		"""Only a main sheet can be run under special dispensation.

		The cap is on the module's final mark, and a re-sitting does not carry
		one: a supplementary is reported as a mark of its own, and an aegrotat
		paper completes the main sitting's result, so it is capped -- or not --
		by the main sheet it completes.
		"""
		if self.special_dispensation and self.sitting != MAIN:
			frappe.throw(
				_("Special dispensation is set on the main sheet. A {0} sheet takes it from there.").format(
					frappe.bold(self.sitting)
				)
			)

	def record_special_dispensation_change(self):
		"""Say so in the activity when the cap goes on or comes off.

		It changes every final mark on the sheet without changing a single mark
		entered, so nothing else on the form would show that it happened.
		"""
		before = self.get_doc_before_save()
		was = bool(before and before.special_dispensation)
		if bool(self.special_dispensation) == was:
			return

		self.add_comment(
			"Info",
			_("Special dispensation set: final marks on this sheet are capped at {0}%.").format(
				f"{SPECIAL_DISPENSATION_CAP:g}"
			)
			if self.special_dispensation
			else _("Special dispensation removed: final marks on this sheet are no longer capped."),
		)

	def before_submit(self):
		"""Submission is the approval step. From here the sheet is the record of
		these marks — the calculation reads it in preference to any Assessment
		Result for the same course."""
		self.validate_it_came_through_the_workflow()
		self.validate_every_mark_accounted_for()
		self.validate_every_student_has_a_comment()
		self.validate_addendum_moderation()
		self.approved_by = frappe.session.user

	def validate_it_came_through_the_workflow(self):
		"""Refuse a submit that did not arrive by way of the Approve action.

		Frappe validates a workflow *transition*, not a state: a plain submit
		leaves the state field untouched, so nothing is compared and nothing
		objects. Worse, Frappe then relabels the document to whichever state
		carries docstatus 1 — so a sheet submitted straight from entry ends up
		reading "Approved" with checking and moderation never done, and no trace
		that they were skipped.

		This runs before the state field is touched, so on the proper path it
		already reads Approved and on a bare submit it still reads whatever the
		sheet was.
		"""
		if self.workflow_state in (APPROVED, RELEASED):
			return

		frappe.throw(
			_(
				"This sheet is {0} and cannot be submitted directly. Approve it through the workflow, so that checking and moderation are not skipped."
			).format(frappe.bold(self.workflow_state))
		)

	def validate_scheme(self):
		if self.mark_scheme:
			return
		scheme = get_scheme(self.course, self.academic_year)
		if not scheme:
			frappe.throw(
				_("{0} has no submitted mark scheme for {1}, so there is nothing to mark against.").format(
					frappe.bold(self.course), frappe.bold(self.academic_year)
				)
			)
		self.mark_scheme = scheme.name

	def validate_no_duplicate_sheet(self):
		# An addendum is a second sheet by design, and does not count against
		# the original either: an amendment of a cancelled original is still
		# the course's one main sheet, with the addendum's students left off it
		# by `validate_each_student_is_on_one_sheet`.
		if self.addendum_to:
			return
		existing = frappe.get_all(
			"Course Mark Sheet",
			filters={
				"course": self.course,
				"academic_term": self.academic_term,
				"sitting": self.sitting,
				"docstatus": ["<", 2],
				"name": ["!=", self.name],
				"addendum_to": ["is", "not set"],
			},
			pluck="name",
			limit=1,
		)
		if existing:
			frappe.throw(
				_("{0} already has a {1} sheet for {2}: {3}.").format(
					frappe.bold(self.course),
					frappe.bold(self.sitting),
					frappe.bold(self.academic_term),
					existing[0],
				)
			)

	def validate_entries(self):
		seen = set()
		for entry in self.entries:
			key = (entry.student, entry.assessment_group)
			if key in seen:
				frappe.throw(
					_("Row {0}: {1} already has a row for {2}.").format(
						entry.idx, frappe.bold(entry.student), frappe.bold(entry.assessment_group)
					)
				)
			seen.add(key)

			if entry.status != MARKED:
				entry.raw_score = 0
				entry.moderated_score = 0
				continue

			maximum = entry.maximum_score or 100
			if entry.raw_score < 0 or entry.raw_score > maximum:
				frappe.throw(
					_("Row {0}: {1} scored {2} out of {3} for {4}, which is not a possible mark.").format(
						entry.idx,
						frappe.bold(entry.student),
						entry.raw_score,
						maximum,
						frappe.bold(entry.assessment_group),
					)
				)

	def validate_marks_are_still_editable(self):
		"""Once the sheet has left the lecturer, the marks are what is under
		review, so they stop being editable. Without this the workflow would only
		be a label — anyone with write access could change a checked mark."""
		if self.is_new() or self.workflow_state in ENTRY_STATES:
			return

		previous = self.get_doc_before_save()
		if not previous:
			return

		def snapshot(doc):
			return {
				(entry.student, entry.assessment_group): (
					entry.raw_score,
					entry.status,
					entry.maximum_score,
				)
				for entry in doc.entries
			}

		if snapshot(self) != snapshot(previous):
			frappe.throw(
				_("The marks cannot be changed while the sheet is {0}. Return it for correction first.").format(
					frappe.bold(self.workflow_state)
				)
			)

		self.validate_moderation_came_from_the_moderation_step()

	def validate_moderation_came_from_the_moderation_step(self):
		"""The adjusted score is a mark too, and it was outside the check above.

		`apply_moderation` and `clear_moderation` set the flag before saving, so
		this only refuses a moderated score edited some other way — a field
		written straight onto the document, which needs no more than the write
		permission an Instructor already holds.
		"""
		if self.flags.moderating:
			return

		previous = self.get_doc_before_save()
		if not previous:
			return

		def moderation(doc):
			return (
				doc.moderation_method,
				doc.moderation_value,
				{
					(entry.student, entry.assessment_group): entry.moderated_score
					for entry in doc.entries
				},
			)

		if moderation(self) != moderation(previous):
			frappe.throw(
				_("Moderation is recorded through Moderate Marks, so that what was done and why is approved along with the marks.")
			)

	def validate_every_mark_accounted_for(self):
		"""A mark that is neither entered nor marked absent is an oversight, and
		approving it would quietly publish an incomplete sheet."""
		outstanding = [
			f"{entry.student} — {entry.assessment_group}"
			for entry in self.entries
			if entry.status == NOT_MARKED
		]
		if outstanding:
			frappe.throw(
				_("{0} mark(s) are neither entered nor marked absent, starting with {1}.").format(
					len(outstanding), frappe.bold(outstanding[0])
				)
			)

	def validate_every_student_has_a_comment(self):
		"""Approval is the Head signing off a result, and a result is a mark and
		what QA made of it. A sheet reaching approval with comments missing means
		nobody said what those marks amount to, which is the checking step half
		done rather than finished."""
		doctype, fieldname = self.remark_source()

		commented = {
			row.student
			for row in frappe.get_all(
				doctype,
				fields=["student", fieldname],
				filters={
					"course": self.course,
					"academic_term": self.academic_term,
					"docstatus": 1,
				},
				limit_page_length=0,
			)
			if row.get(fieldname)
		}

		missing = sorted({entry.student for entry in self.entries} - commented)
		if missing:
			frappe.throw(
				_("{0} student(s) have no comment yet, starting with {1}. Add them from the QA review.").format(
					len(missing), frappe.bold(missing[0])
				)
			)

	def remark_source(self):
		"""Where QA's comment on this sheet's results is filed. A supplementary
		is its own result with its own comment; a main or aegrotat sheet settles
		the course, so its comment is the course's Academic Remark."""
		if self.sitting == SUPPLEMENTARY:
			return "Supplementary Academic Remark", "supp_remark"
		return "Academic Remark", "remark"

	# -- marks ---------------------------------------------------------------

	def effective_score(self, entry):
		"""The mark that counts, or None where there is not one: the moderated
		score while moderation stands, otherwise the score as awarded."""
		if entry.status != MARKED:
			return None
		if self.moderation_method in (MODERATION_LINEAR, MODERATION_FLAT):
			return entry.moderated_score
		return entry.raw_score

	def outstanding_count(self):
		"""How many marks are still neither entered nor accounted for as absent."""
		return sum(1 for entry in self.entries if entry.status == NOT_MARKED)

	def _apply_changes(self, changes):
		"""Put a batch of marks onto the entries in memory, as (applied, ignored).

		Apart from `save_marks`, which saves afterwards, this is what lets
		`mark_totals` work out what the sheet would come to without writing
		anything: the same marks, through the same door.
		"""
		by_key = {entry_key(entry.student, entry.assessment_group): entry for entry in self.entries}
		applied = 0
		ignored = 0

		for change in changes:
			entry = by_key.get(entry_key(change.get("student"), change.get("assessment_group")))
			if not entry:
				ignored += 1
				continue

			status = change.get("status")
			if status not in (NOT_MARKED, MARKED, ABSENT):
				frappe.throw(_("{0} is not a mark status.").format(frappe.bold(status)))

			entry.status = status
			entry.raw_score = float(change.get("raw_score") or 0) if status == MARKED else 0
			applied += 1

		return applied, ignored

	@frappe.whitelist()
	def approve_semester_mark(self):
		"""Sign off the coursework so the semester mark can go to students.

		The exams are marked weeks after the coursework is, and a student is
		entitled to know what they are carrying into the exam room. Approving the
		whole sheet cannot say that -- the exam marks are not there yet -- so the
		coursework half is signed off on its own, and only it travels.

		It is a signature, not a switch: who gave it and when are recorded, and
		it comes off by itself the moment a coursework mark changes underneath
		it. Refused while any coursework is still outstanding, because a semester
		mark worked out from half the marks is not the semester mark.
		"""
		frappe.only_for(("Education Manager", "System Manager"))

		if self.semester_mark_approved:
			frappe.throw(_("The semester mark has already been signed off."))

		outstanding = self.unmarked_coursework()
		if outstanding:
			frappe.throw(
				_("These coursework assessments are not marked yet: {0}.").format(
					", ".join(sorted(outstanding))
				)
			)

		self.semester_mark_approved = 1
		self.semester_mark_approved_by = frappe.session.user
		self.semester_mark_approved_on = now_datetime()
		self.flags.ignore_validate_update_after_submit = True
		self.save()
		self.add_comment(
			"Info",
			_("Semester mark signed off. Students may see it once the term's Semester Mark release date passes."),
		)
		return {"approved": True}

	@frappe.whitelist()
	def withdraw_semester_mark(self):
		"""Take the signature off, and the semester mark away from students."""
		frappe.only_for(("Education Manager", "System Manager"))

		if not self.semester_mark_approved:
			return {"approved": False}

		self._clear_semester_mark_approval()
		self.save()
		self.add_comment("Info", _("Semester mark sign-off withdrawn."))
		return {"approved": False}

	def _clear_semester_mark_approval(self):
		self.semester_mark_approved = 0
		self.semester_mark_approved_by = None
		self.semester_mark_approved_on = None
		self.flags.ignore_validate_update_after_submit = True

	def unmarked_coursework(self):
		"""The coursework assessments still waiting on a mark, as a set.

		Named by assessment rather than counted, so a refusal can say which.
		"""
		components = self.assessment_components()
		return {
			entry.assessment_group
			for entry in self.entries
			if entry.status == NOT_MARKED
			and components.get(entry.assessment_group) == COURSEWORK
		}

	@frappe.whitelist()
	def mark_totals(self, changes=None):
		"""What each student's semester and final mark currently come to.

		For the entry grid, so a lecturer can see a mark land in the totals
		instead of guessing at the weightings. `changes` carries the cells typed
		but not yet saved, applied here in memory; nothing is written.

		Worked out by asking for the QA review and keeping two of its columns,
		rather than by a calculation of its own. The weightings already exist
		twice too often -- the portal's grades page was built this way after the
		browser had its own copy of them and they drifted -- and the number a
		lecturer is entering against has to be the number QA will read.

		A supplementary sheet is one paper and has no semester or final mark of
		its own, so it gets none here either.
		"""
		if isinstance(changes, str):
			changes = frappe.parse_json(changes)
		if changes:
			self._apply_changes(changes)

		review = self.qa_review()
		if review["mode"] == "supplementary":
			return {}

		return {
			row["student"]: {
				"dp": row["dp"],
				"final_mark": row["final_mark"],
				"uncapped_final_mark": row.get("uncapped_final_mark", ""),
			}
			for row in review["rows"]
		}

	@frappe.whitelist()
	def student_names(self):
		"""What to call each student on this sheet, as {id: name}.

		Asked for rather than read off the entry rows: `student_name` on a row is
		the name as it was captured when the sheet was generated, and how a class
		is named is a Marking Settings question that has to take effect on sight
		rather than when somebody next regenerates a sheet.

		Whitelisted for the entry grid, which draws the names in the browser. The
		list comes off the sheet and never from the caller, so this cannot be asked
		about a student who is not on it.
		"""
		from education_extension.education_extension.doctype.marking_settings.marking_settings import (
			display_names,
		)

		return display_names([entry.student for entry in self.entries])

	def mark_grid(self):
		"""The sheet laid out the way the entry grid lays it out, for printing.

		A mark sheet is signed, filed and argued over on paper, and what is read
		there has to be the grid the marks went into -- students down,
		assessments across. The standard print format walks the child table
		instead: on this site's seventy-student sheet it came out as 561 rows of
		one mark each, 629KB, with the student number nowhere on it.

		The rows come off the sheet in the order they are stored, which is the
		order `get_students` put them in and the order the grid shows. Sorting
		them again here would print a sheet that does not match the screen it
		was checked against.

		The DP and the final mark come from `mark_totals`, so the printed number
		and the lecturer's number cannot be two different calculations -- the
		weightings live in the course mark scheme and are read there once.

		Everything the format prints is assembled here rather than in the
		template, the way Proof of Registration does it: the template stays
		declarative, and what a signed mark sheet says can be checked without
		rendering anything.
		"""
		assessments = []
		maximum = {}
		rows = []
		by_student = {}
		names = self.student_names()

		for entry in self.entries:
			if entry.student not in by_student:
				by_student[entry.student] = {}
				rows.append(
					{
						"student": entry.student,
						"student_name": names.get(entry.student, entry.student),
						"cells": by_student[entry.student],
					}
				)
			if entry.assessment_group not in maximum:
				assessments.append(entry.assessment_group)
			# Headed with the largest rather than with whichever row came first:
			# the maximum belongs to the entry, and nothing on the sheet says two
			# students sat one assessment out of the same total.
			maximum[entry.assessment_group] = max(
				maximum.get(entry.assessment_group, 0), entry.maximum_score or 100
			)
			by_student[entry.student][entry.assessment_group] = entry

		# Coursework first, then the semester mark it adds up to, then the exams:
		# the order the entry grid draws its columns in, so the paper reads left
		# to right the way the mark is built. Split the way the entry grid splits
		# it -- anything the scheme does not call coursework is on the exam side
		# -- and otherwise left in the order the sheet carries them.
		components = self.assessment_components()
		coursework = [a for a in assessments if components.get(a) == COURSEWORK]
		examination = [a for a in assessments if components.get(a) != COURSEWORK]

		# A failed total is not a reason to refuse to print the marks, but it
		# must not read as a student with nothing entered either -- the same
		# reasoning as the entry grid, which shows "?" rather than a dash.
		totals = {}
		totals_failed = False
		if self.sitting != SUPPLEMENTARY:
			try:
				totals = self.mark_totals()
			except Exception:
				frappe.log_error(title=f"Mark grid totals: {self.name}")
				totals_failed = True

		# QA's comment on each result, as filed: printed where it has been added
		# and left blank where it has not, so a sheet printed for checking has a
		# box to write it in. Read from the remark records the QA review writes,
		# which is what approval checks for, so the paper and the approval
		# cannot disagree about who has one.
		from education_extension.education_extension.marking import _course_remarks

		remarks = _course_remarks(self.course, self.academic_term, *self.remark_source())

		for row in rows:
			row["remark"] = remarks.get(row["student"], "")
			cells = row.pop("cells")
			row["coursework"] = [self.printed_mark(cells.get(a)) for a in coursework]
			row["examination"] = [self.printed_mark(cells.get(a)) for a in examination]
			row["cells"] = row["coursework"] + row["examination"]
			total = totals.get(row["student"]) or {}
			row["dp"] = "?" if totals_failed else total.get("dp", NO_MARK)
			row["final_mark"] = "?" if totals_failed else total.get("final_mark", NO_MARK)
			row["uncapped_final_mark"] = "" if totals_failed else total.get("uncapped_final_mark", "")

		def columns(groups):
			return [
				{"assessment_group": assessment, "out_of": f"{maximum[assessment]:g}"}
				for assessment in groups
			]

		return {
			"coursework": columns(coursework),
			"examination": columns(examination),
			# Both halves in print order, for anything that wants every column
			# without caring where the semester mark falls.
			"assessments": columns(coursework + examination),
			# A supplementary sheet is one paper standing in for an exam, not a
			# course, so it has no semester or final mark of its own -- the same
			# rule the entry grid and `mark_totals` go by.
			"totals_apply": self.sitting != SUPPLEMENTARY,
			"totals_failed": totals_failed,
			# Printed as a note, with what the cap took each final mark down from
			# beside it, so the paper says why a column of fifties is one.
			"special_dispensation": (
				{"cap": f"{SPECIAL_DISPENSATION_CAP:g}"} if self.special_dispensation else None
			),
			"rows": rows,
			"entered": len(self.entries) - self.outstanding_count(),
			"outstanding": self.outstanding_count(),
			"printed_on": formatdate(nowdate(), "yyyy MMMM d"),
			# The adjustment, where one stands. Asked the way `effective_score`
			# asks it, so the sheet cannot print as moderated while the marks
			# are being read as raw, or the other way about.
			"moderation": (
				{
					"method": self.moderation_method,
					"value": f"{flt(self.moderation_value):g}",
					"by": _full_name(self.moderated_by),
					"reason": self.moderation_reason or "",
				}
				if self.moderation_method in (MODERATION_LINEAR, MODERATION_FLAT)
				else None
			),
			"semester_mark_approved_by": _full_name(self.semester_mark_approved_by),
			# Who has handled the sheet so far, for the strip it gets signed on.
			# Named from the trail rather than left blank, so a sheet that has
			# already been checked prints as one -- and a step nobody has taken
			# yet prints an empty line to sign, which is the point of printing it.
			"signatories": [
				{"role": _("Lecturer"), "name": _full_name(self.entered_by)},
				{"role": _("Checked By"), "name": _full_name(self.checked_by)},
				{"role": _("Approved By"), "name": _full_name(self.approved_by)},
			],
		}

	@staticmethod
	def printed_mark(entry):
		"""One cell of the printed grid: the mark as it was entered.

		`None` where the sheet has no row at all, which is not the same as a row
		with no mark yet. A re-sitting carries only the papers being sat again,
		so the difference is a cell nobody can fill against a cell waiting to be
		filled -- and on paper, an empty box is somewhere to write.
		"""
		if entry is None:
			return {"status": None, "text": ""}
		if entry.status == ABSENT:
			return {"status": ABSENT, "text": "A"}
		if entry.status == MARKED:
			# `:g` rather than `round_half_up`: this is the mark as awarded, and
			# a half mark that was entered should print as one. It drops the
			# trailing zero a Float carries, so 50.0 prints as 50.
			return {"status": MARKED, "text": f"{flt(entry.raw_score):g}"}
		return {"status": NOT_MARKED, "text": ""}

	@frappe.whitelist()
	def save_marks(self, changes):
		"""Apply a batch of marks from the entry grid.

		The grid sends only the cells that changed, so a lecturer working through
		a course of eighty students is not posting eight hundred rows back on every
		save. Anything the sheet does not have a row for is ignored rather than
		created: the roll comes from the enrolment, not from the browser.
		"""
		if self.workflow_state not in ENTRY_STATES:
			frappe.throw(_("Marks can only be entered while the sheet is with the lecturer."))

		if isinstance(changes, str):
			changes = frappe.parse_json(changes)

		# A signed-off semester mark is a published number: a student may already
		# have seen it. Changing a coursework mark underneath it takes the
		# signature off, the way a moderation comes off below, so the DP a
		# student was shown is never quietly replaced by a different one.
		#
		# Judged by what the coursework holds afterwards, not by which cells were
		# posted. The grid sends any cell that fired a change, and one typed over
		# and put back still arrives -- so a batch of exam marks carrying a
		# coursework cell at its old value took the DP away from students while
		# saying a coursework mark had changed, when none had.
		components = self.assessment_components()
		coursework = [
			entry for entry in self.entries if components.get(entry.assessment_group) == COURSEWORK
		]
		before = [_mark_of(entry) for entry in coursework]

		applied, ignored = self._apply_changes(changes)

		coursework_changed = before != [_mark_of(entry) for entry in coursework]
		semester_mark_withdrawn = bool(coursework_changed and self.semester_mark_approved)
		if semester_mark_withdrawn:
			self._clear_semester_mark_approval()

		# An adjustment is worked out from the marks and approved as a pair with
		# them, so a mark changing afterwards leaves it describing numbers that
		# are no longer there. A sheet returned for correction keeps its
		# moderation -- nothing on the way back to the lecturer takes it off --
		# and without this the corrected mark went in, `effective_score` went on
		# returning the old moderated figure, and the sheet was approved on it.
		# The QA review showed the same stale number, so nobody could see it.
		#
		# Discarded rather than recalculated. Re-applying the same method to the
		# new marks would put an adjustment nobody approved onto the sheet, which
		# is the thing `validate_moderation_came_from_the_moderation_step` exists
		# to prevent. The raw marks stand and QA moderates again, in the step
		# where that is recorded.
		withdrawn = applied and self.moderation_method in (MODERATION_LINEAR, MODERATION_FLAT)
		if withdrawn:
			method, value = self.moderation_method, self.moderation_value
			self.discard_moderation()
			# Only here, so the guard still covers an ordinary mark save. It has
			# to be set for this one: the moderated scores are changing, and
			# outside this branch that is exactly what it refuses.
			self.flags.moderating = True

		self.entered_by = frappe.session.user
		self.save()

		if withdrawn:
			self.add_comment(
				"Info",
				_(
					"The {0} moderation of {1} was taken off: the marks it was worked "
					"out from have been corrected. Moderate again before approving."
				).format(method, value),
			)

		if semester_mark_withdrawn:
			self.add_comment(
				"Info",
				_(
					"The semester mark sign-off was taken off: a coursework mark has "
					"changed. Sign it off again once the marks are right."
				),
			)
		# `ignored` is reported rather than swallowed: a cell the sheet does not
		# recognise is far more likely a bug than a hostile browser, and saying
		# nothing is how a save that saved nothing looks like it worked.
		return {
			"applied": applied,
			"ignored": ignored,
			"outstanding": self.outstanding_count(),
			# So the grid can say so. A moderation disappearing with no word is
			# how QA ends up approving a sheet they think is still adjusted.
			"moderation_withdrawn": bool(withdrawn),
			"semester_mark_withdrawn": semester_mark_withdrawn,
		}

	# Once the marks are in, the sheet stops being a grid to fill and becomes a
	# set of results to read. These are the states where that is what it is.
	REVIEW_STATES = (SUBMITTED_FOR_CHECKING, CHECKED, MODERATED, APPROVED, RELEASED)

	@frappe.whitelist()
	def qa_review(self):
		"""The sheet as a reviewer reads it: a row per student with every score,
		the semester mark, the final mark and the comments.

		Built from the sheet's own entries rather than from where marks normally
		come from, because a sheet under review is not approved and so is not yet
		the record. The rows are assembled by the same function the Course Results
		report uses, so checking a sheet and reporting on it cannot show the same
		course two different ways.
		"""
		from education_extension.education_extension.marking import review_rows

		moderated = self.moderation_method in (MODERATION_LINEAR, MODERATION_FLAT)

		if self.sitting == SUPPLEMENTARY:
			# One paper, reported on its own. A semester mark and a final mark
			# belong to the course, and this sheet is not the course.
			return {
				"mode": "supplementary",
				"criteria": [],
				"rows": self.supplementary_rows(),
				"moderated": moderated,
			}

		scheme = frappe.get_doc("Course Mark Scheme", self.mark_scheme)
		criteria = [
			{"assessment_group": row.assessment_group, "component": row.component}
			for row in scheme.criteria
		]

		if self.sitting == AEGROTAT:
			# An aegrotat paper only makes sense read against the course it belongs
			# to, so the rest of the marks come from the main sheet and the ones
			# sat here are pointed out.
			rows, sourced_here = self.aegrotat_rows(scheme)
			for row in rows:
				row["aegrotat"] = sorted(sourced_here.get(row["student"], ()))
			return {"mode": "aegrotat", "criteria": criteria, "rows": rows, "moderated": moderated}

		# Built here rather than above: the two branches that have already
		# returned do not read it, and the aegrotat one works out its own from
		# the main sheet as well as this one. Assembling it up front meant
		# walking every mark on the sheet before discarding the result, and
		# calling `self.marks()` twice over on an aegrotat review.
		by_student = {entry.student: [] for entry in self.entries}
		for row in self.marks():
			by_student[row["student"]].append(row)

		return {
			"mode": "main",
			"criteria": criteria,
			"rows": review_rows(self.course, self.academic_term, scheme.criteria, by_student),
			"moderated": moderated,
		}

	def supplementary_rows(self):
		"""A row per student sitting the supplementary: their mark and its comment."""
		from education_extension.education_extension.doctype.marking_settings.marking_settings import (
			order_students,
		)
		from education_extension.education_extension.marking import _course_remarks, _student_names

		marks = {}
		for entry in self.entries:
			score = self.effective_score(entry)
			marks[entry.student] = (
				f"{round_half_up(score / (entry.maximum_score or 100) * 100)}%"
				if score is not None
				else ("Absent" if entry.status == ABSENT else "-")
			)

		comments = _course_remarks(
			self.course, self.academic_term, "Supplementary Academic Remark", "supp_remark"
		)
		names = _student_names(marks)

		return [
			{
				"student": student,
				"student_name": names.get(student, student),
				"supplementary": marks[student],
				"supp_remark": comments.get(student, ""),
				"missing": [] if marks[student] != "-" else ["Supplementary Exam"],
			}
			for student in order_students(list(marks))
		]

	def aegrotat_rows(self, scheme):
		"""The course as it stands once this sheet's papers are counted.

		The other marks come from the main sheet, because an aegrotat paper is only
		meaningful as part of the result it completes. The aegrotat marks displace
		the ones they stand in for through the rule that already governs that, so
		nothing here decides precedence a second time.
		"""
		from education_extension.education_extension.marking import review_rows

		main = self.main_sheets()

		by_student = {}
		for name in main:
			for row in frappe.get_doc("Course Mark Sheet", name).marks():
				by_student.setdefault(row["student"], []).append(row)

		sourced_here = {}
		for row in self.marks():
			by_student.setdefault(row["student"], []).append(row)
			sourced_here.setdefault(row["student"], set()).add(row["assessment_group"])

		# Only the students sitting this one, not the whole cohort of the main sheet.
		mine = {entry.student for entry in self.entries}
		by_student = {student: rows for student, rows in by_student.items() if student in mine}

		return review_rows(self.course, self.academic_term, scheme.criteria, by_student), sourced_here

	@frappe.whitelist()
	def generate_entries(self):
		"""Build a row per student per assessment from the course's scheme.

		Re-runnable while the sheet is with the lecturer: rows already carrying a
		mark are kept, rows for students no longer enrolled are dropped, and
		anything newly required is added.
		"""
		if self.workflow_state not in ENTRY_STATES:
			frappe.throw(_("Entries can only be generated while the sheet is awaiting or in entry."))

		wanted = self.unclaimed_entries()
		if not wanted:
			frappe.throw(self.nothing_to_generate_message())

		existing = {(entry.student, entry.assessment_group): entry for entry in self.entries}

		self.entries = []
		for student, assessment_group in wanted:
			kept = existing.get((student, assessment_group))
			self.append(
				"entries",
				{
					"student": student,
					"assessment_group": assessment_group,
					"raw_score": kept.raw_score if kept else 0,
					"moderated_score": kept.moderated_score if kept else 0,
					"status": kept.status if kept else NOT_MARKED,
					"maximum_score": (kept.maximum_score if kept else None) or 100,
				},
			)

		self.save()
		return {
			"students": len({student for student, _group in wanted}),
			"entries": len(self.entries),
		}

	@frappe.whitelist()
	def scheme_change(self):
		"""What moving to the course's current scheme would do, or None.

		A Course Mark Scheme is submittable, so correcting one means cancelling
		and amending it -- which leaves a *new* scheme and the sheet still
		stamped with the old, now cancelled, one. The stamp is deliberate: a
		reprint has to reproduce the marks it was worked out under. But nothing
		could move it afterwards, so a sheet went on being marked against a
		scheme somebody had already withdrawn.
		"""
		# An addendum is marked against the original's scheme whatever has
		# happened to the scheme since, so its students are weighted like the
		# class they were left out of.
		if self.addendum_to:
			return None
		current = get_scheme(self.course, self.academic_year)
		if not current or current.name == self.mark_scheme:
			return None

		was = {row.assessment_group for row in self.scheme_criteria()}
		now = {row.assessment_group for row in current.criteria}
		removed = sorted(was - now)

		return {
			"stamped": self.mark_scheme,
			"current": current.name,
			"added": sorted(now - was),
			"removed": removed,
			# Named rather than counted: these are marks somebody typed, and the
			# assessment they belong to is no longer on the scheme, so moving to
			# it throws them away.
			"marks_lost": sorted(
				{
					entry.assessment_group
					for entry in self.entries
					if entry.assessment_group in removed and entry.status != NOT_MARKED
				}
			),
		}

	def scheme_criteria(self):
		"""The criteria of the scheme this sheet is stamped with, cancelled or not."""
		if not self.mark_scheme:
			return []
		return frappe.get_doc("Course Mark Scheme", self.mark_scheme).criteria

	@frappe.whitelist()
	def restamp_scheme(self):
		"""Move the sheet onto the course's current scheme, keeping the marks.

		Everything the old scheme still describes keeps its mark; an assessment
		it has gained is added empty, and one it has lost goes, which is why
		`scheme_change` says what that costs before this is called.

		A moderation and a semester-mark sign-off both go with it. Each was
		worked out or given under weightings that have just changed, and neither
		means anything against the new ones -- the same reason a moderation comes
		off when a mark is corrected.
		"""
		frappe.only_for(("Academics User", "Education Manager", "System Manager"))

		if self.workflow_state not in ENTRY_STATES:
			frappe.throw(
				_(
					"The scheme can only be changed while the sheet is with the lecturer. "
					"Return it for correction first."
				)
			)

		if self.addendum_to:
			frappe.throw(
				_("An addendum is marked against the scheme of {0}.").format(frappe.bold(self.addendum_to))
			)
		change = self.scheme_change()
		if not change:
			frappe.throw(_("This sheet is already on the current mark scheme."))

		moderated = self.moderation_method in (MODERATION_LINEAR, MODERATION_FLAT)
		if moderated:
			self.discard_moderation()
			self.flags.moderating = True
		signed_off = bool(self.semester_mark_approved)
		if signed_off:
			self._clear_semester_mark_approval()

		self.mark_scheme = change["current"]
		self.generate_entries()

		self.add_comment(
			"Info",
			_("Mark scheme moved from {0} to {1}. Added: {2}. Removed: {3}.").format(
				change["stamped"],
				change["current"],
				", ".join(change["added"]) or _("nothing"),
				", ".join(change["removed"]) or _("nothing"),
			),
		)
		if moderated:
			self.add_comment(
				"Info",
				_("The moderation came off: it was worked out under the previous scheme."),
			)
		if signed_off:
			self.add_comment(
				"Info",
				_("The semester mark sign-off came off: it was given under the previous scheme."),
			)

		return dict(change, moderation_withdrawn=moderated, semester_mark_withdrawn=signed_off)

	def wanted_entries(self):
		"""Which (student, assessment) pairs belong on this sheet.

		Main covers everyone enrolled across every assessment the scheme weights.
		A re-sitting covers neither: only the students entitled to it, and only the
		assessments they are actually sitting again. Generating a re-sit sheet the
		way a main one is generated would put the whole cohort on it and then
		refuse to approve until every irrelevant cell was marked absent.
		"""
		if self.sitting == MAIN:
			scheme = frappe.get_doc("Course Mark Scheme", self.mark_scheme)
			return [
				(student, row.assessment_group)
				for student in self.get_students()
				for row in scheme.criteria
			]

		if self.sitting == SUPPLEMENTARY:
			return [(student, SUPPLEMENTARY_GROUP) for student in self.supplementary_students()]

		if self.sitting == AEGROTAT:
			return self.aegrotat_entries()

		frappe.throw(
			_("{0} is not a sitting a sheet can be generated for.").format(frappe.bold(self.sitting))
		)

	def unclaimed_entries(self):
		"""`wanted_entries`, less the students another live sheet already has.

		On an addendum, that is precisely the students the original missed. On
		any other sheet there is normally no other sheet, so it changes nothing
		-- except on the amendment of an original that has an addendum, which
		would otherwise take the addendum's students a second time.
		"""
		wanted = self.wanted_entries()
		taken = self.students_on_other_sheets({student for student, _group in wanted})
		return [(student, group) for student, group in wanted if student not in taken]

	def supplementary_students(self):
		"""Everyone QA has given the SUPP comment for this course and term.

		Entitlement is a QA judgement rather than a mark threshold — the legend
		distinguishes a supplementary from a subminimum failure that does not
		qualify for one — so the comment is what decides it."""
		from education_extension.education_extension.doctype.marking_settings.marking_settings import (
			order_students,
		)

		return order_students(
			frappe.get_all(
				"Academic Remark",
				filters={
					"course": self.course,
					"academic_term": self.academic_term,
					"remark": SUPPLEMENTARY_COMMENT,
					"docstatus": 1,
				},
				pluck="student",
				limit_page_length=0,
			)
		)

	def main_sheets(self):
		"""Every live main sheet for this course and term: the original and any
		addendum to it. An aegrotat completes a main result, and since an
		addendum a student's main marks -- and their absence -- may be on either.
		"""
		return frappe.get_all(
			"Course Mark Sheet",
			filters={
				"course": self.course,
				"academic_term": self.academic_term,
				"sitting": MAIN,
				"docstatus": ["<", 2],
			},
			pluck="name",
			order_by="creation asc",
			limit_page_length=0,
		)

	def aegrotat_entries(self):
		"""Whoever missed a sitting, and only what they missed.

		Read off the main sheet, which is the only place an absence is recorded —
		an Assessment Result cannot say a student was absent, only that there is no
		mark, which is not the same thing.
		"""
		from education_extension.education_extension.doctype.marking_settings.marking_settings import (
			order_students,
		)

		main = self.main_sheets()
		if not main:
			frappe.throw(
				_(
					"{0} has no main sheet for {1}, and an absence is only recorded on one. "
					"Open the main sheet first."
				).format(frappe.bold(self.course), frappe.bold(self.academic_term))
			)

		entitled = set(
			frappe.get_all(
				"Academic Remark",
				filters={
					"course": self.course,
					"academic_term": self.academic_term,
					"remark": AEGROTAT_COMMENT,
					"docstatus": 1,
				},
				pluck="student",
				limit_page_length=0,
			)
		)
		if not entitled:
			return []

		absences = frappe.get_all(
			"Course Mark Sheet Entry",
			fields=["student", "assessment_group"],
			filters={
				"parent": ["in", main],
				"parenttype": "Course Mark Sheet",
				"status": ABSENT,
				"student": ["in", list(entitled)],
			},
			limit_page_length=0,
		)

		# Only exams are sat again; a missed test already counts as zero.
		components = self.assessment_components()

		by_student = {}
		for row in absences:
			if components.get(row.assessment_group) == COURSEWORK:
				continue
			by_student.setdefault(row.student, []).append(row.assessment_group)

		return [
			(student, group)
			for student in order_students(list(by_student))
			for group in sorted(by_student[student])
		]

	def nothing_to_generate_message(self):
		if self.addendum_to:
			return _("Every student who belongs on {0} is on it or on an addendum to it already, so there is nobody to add.").format(
				frappe.bold(self.addendum_to)
			)
		if self.sitting == SUPPLEMENTARY:
			return _("Nobody is marked {0} for {1} in {2}, so there is no supplementary to sit.").format(
				frappe.bold(SUPPLEMENTARY_COMMENT), frappe.bold(self.course), frappe.bold(self.academic_term)
			)
		if self.sitting == AEGROTAT:
			return _(
				"Nobody marked {0} for {1} in {2} missed an exam. Being absent is not enough on "
				"its own — an aegrotat needs the comment, which is how QA records that the "
				"documentation was seen."
			).format(
				frappe.bold(AEGROTAT_COMMENT),
				frappe.bold(self.course),
				frappe.bold(self.academic_term),
			)
		return _("No students are enrolled for {0} in {1}.").format(
			frappe.bold(self.course), frappe.bold(self.academic_term)
		)

	def get_students(self):
		"""Whose marks belong on this sheet, in the order Marking Settings lists a
		class in: the student group's members when one is named, otherwise everyone
		enrolled for the course this term."""
		if self.student_group:
			return order_students(
				frappe.get_all(
					"Student Group Student",
					filters={"parent": self.student_group, "parenttype": "Student Group", "active": 1},
					pluck="student",
					limit_page_length=0,
				)
			)

		# The course sits in the enrolment's child table, so this joins rather than
		# reading one side and then the other: every submitted enrolment in the
		# term came back first, then went out again as an IN-list of a few hundred
		# names, for each course in turn. `generate_sheets` does this once per
		# course, around sixty times in a run.
		return order_students(
			frappe.get_all(
				"Program Enrollment",
				filters=[
					["Program Enrollment", "academic_term", "=", self.academic_term],
					["Program Enrollment", "docstatus", "=", 1],
					["Program Enrollment Course", "course", "=", self.course],
				],
				pluck="student",
				distinct=True,
				limit_page_length=0,
			)
		)

	# -- moderation ----------------------------------------------------------

	@frappe.whitelist()
	def apply_moderation(self, moderation_method, value, reason):
		"""Adjust the cohort, leaving every raw score untouched.

		Recorded on the sheet — method, value, reason and author — so the Head
		approves the adjustment along with the marks.

		The first argument is deliberately not called `method`. Frappe dispatches
		a whitelisted document method as `doc.run_method(method, **args)`, so a
		parameter of that name collides with `run_method`'s own and the call dies
		with a TypeError before this body runs. The dialog field is named to
		match, and both have to stay that way.
		"""
		frappe.only_for(MODERATION_ROLES)
		if self.workflow_state not in (CHECKED, MODERATED):
			frappe.throw(_("Moderation belongs between checking and approval."))
		if moderation_method not in (MODERATION_LINEAR, MODERATION_FLAT):
			frappe.throw(
				_("{0} is not a moderation method.").format(frappe.bold(moderation_method))
			)
		if not reason:
			frappe.throw(_("Moderation needs a reason."))

		value = float(value)
		# Refused here as well as at approval, so the mismatch is caught where
		# it is made rather than a step later.
		problem = self.addendum_moderation_problem(moderation_method, value)
		if problem:
			frappe.throw(problem)
		for entry in self.entries:
			if entry.status != MARKED:
				continue
			entry.moderated_score = moderated_value(
				entry.raw_score, entry.maximum_score or 100, moderation_method, value
			)

		self.moderation_method = moderation_method
		self.moderation_value = value
		self.moderation_reason = reason
		self.moderated_by = frappe.session.user
		self.moderated_on = now_datetime()
		self.flags.moderating = True
		self.save()
		return self.moderation_summary()

	@frappe.whitelist()
	def clear_moderation(self):
		"""Put the raw marks back."""
		frappe.only_for(MODERATION_ROLES)
		if self.workflow_state not in (CHECKED, MODERATED):
			frappe.throw(_("Moderation can only be cleared before approval."))

		self.discard_moderation()
		self.flags.moderating = True
		self.save()

	def discard_moderation(self):
		"""Take the adjustment off the sheet, leaving every raw score alone.

		Does not save. The two callers save for their own reasons and one of them
		is in the middle of writing marks, so saving here would be a second write
		and a second round of validation.
		"""
		for entry in self.entries:
			entry.moderated_score = 0
		self.moderation_method = MODERATION_NONE
		self.moderation_value = None
		self.moderation_reason = None
		self.moderated_by = None
		self.moderated_on = None

	def moderation_summary(self):
		moderated = [e for e in self.entries if e.status == MARKED]
		if not moderated:
			return {"adjusted": 0}
		return {
			"adjusted": len(moderated),
			"average_before": sum(e.raw_score for e in moderated) / len(moderated),
			"average_after": sum(e.moderated_score for e in moderated) / len(moderated),
		}

	# -- what the calculation reads -----------------------------------------

	def assessment_components(self):
		"""Which half of the mark each assessment belongs to, from the scheme."""
		if not self.mark_scheme:
			return {}
		return {
			row.assessment_group: row.component
			for row in frappe.get_all(
				"Course Mark Scheme Criterion",
				fields=["assessment_group", "component"],
				filters={"parent": self.mark_scheme, "parenttype": "Course Mark Scheme"},
				limit_page_length=0,
			)
		}

	def marks(self):
		"""The sheet's marks in the shape the calculation reads results in.

		An approved sheet is the record for its course. Nothing is copied into
		Assessment Result: that doctype recomputes its total from child detail rows
		and wants an Assessment Plan behind it, so writing one from here would mean
		threading plans through the sheet and keeping the same mark in two places.
		"""
		components = self.assessment_components()

		rows = []
		for entry in self.entries:
			score = self.effective_score(entry)
			if score is None:
				# A missed test or assignment scores nothing; there is no re-sitting
				# for one. A missed exam contributes nothing at all, leaving the
				# course incomplete until an aegrotat paper answers for it.
				#
				# UNDECIDED: a student who missed an exam and was not given the
				# AEGRO comment sits here indefinitely — no aegrotat is coming and
				# nothing scores them zero. Whether that should become a zero, an F,
				# or wait on a QA ruling has not been settled. See the design note.
				if entry.status == ABSENT and components.get(entry.assessment_group) == COURSEWORK:
					score = 0
				else:
					continue
			rows.append(
				{
					"student": entry.student,
					"course": self.course,
					"assessment_group": entry.assessment_group,
					"sitting": self.sitting,
					"total_score": score,
					"maximum_score": entry.maximum_score or 100,
					# Read off the sheet the mark comes from, so a capped module
					# reads as capped wherever its marks are added up.
					"special_dispensation": self.special_dispensation,
				}
			)
		return rows


@frappe.whitelist()
def return_for_correction(name, reason):
	"""Send a sheet back to the lecturer, recording who returned it and why.

	Available while the sheet is still in draft. An approved sheet has to be
	cancelled and amended instead, which is the heavier trail an already-approved
	mark deserves.
	"""
	if not reason:
		frappe.throw(_("Returning a sheet needs a reason."))

	sheet = frappe.get_doc("Course Mark Sheet", name)
	if sheet.docstatus != 0:
		frappe.throw(_("An approved sheet has to be cancelled and amended, not returned."))
	if sheet.workflow_state in ENTRY_STATES:
		frappe.throw(_("The sheet is already with the lecturer."))

	sheet.return_reason = "{0} — {1}".format(frappe.session.user, reason)
	sheet.workflow_state = IN_ENTRY
	sheet.save()
	sheet.add_comment("Comment", _("Returned for correction: {0}").format(reason))
	return sheet.workflow_state


@frappe.whitelist()
def open_addendum(name):
	"""Open a sheet for the students an approved sheet left out, or return the
	one already open.

	The way to give marks to a student missed off a sheet that has since been
	approved -- see the note above `validate_addendum`. Refused where nobody is
	missing, so it cannot leave an empty sheet behind.
	"""
	frappe.only_for(MODERATION_ROLES)

	original = frappe.get_doc("Course Mark Sheet", name)
	# From an addendum, add to the sheet it adds to, so they do not chain.
	if original.addendum_to:
		original = frappe.get_doc("Course Mark Sheet", original.addendum_to)
	if original.docstatus != 1:
		frappe.throw(
			_("Only an approved sheet takes an addendum. Until then, generate its entries again to add anyone missing.")
		)

	# One at a time, so two people chasing the same missing students do not
	# open a sheet each.
	already_open = frappe.get_all(
		"Course Mark Sheet",
		filters={"addendum_to": original.name, "docstatus": 0},
		pluck="name",
		limit=1,
	)
	if already_open:
		return {"name": already_open[0], "opened": False}

	addendum = frappe.get_doc(
		dict(
			{fieldname: original.get(fieldname) for fieldname in ADDENDUM_COPIES},
			doctype="Course Mark Sheet",
			addendum_to=original.name,
			workflow_state=AWAITING_ENTRY,
		)
	)
	# Asked before inserting, so finding nobody missing leaves nothing behind.
	if not addendum.unclaimed_entries():
		frappe.throw(addendum.nothing_to_generate_message())

	addendum.insert()
	addendum.generate_entries()

	students = sorted({entry.student for entry in addendum.entries})
	original.add_comment(
		"Info",
		_("Addendum {0} opened for {1} student(s) missing from this sheet: {2}.").format(
			addendum.name, len(students), ", ".join(students)
		),
	)
	return {"name": addendum.name, "opened": True, "students": len(students)}


@frappe.whitelist()
def generate_sheets(academic_year, academic_term, sitting="Main", courses=None):
	"""Open a sheet for every course that has a mark scheme for the year.

	Re-runnable: a course that already has a sheet for the term and sitting is
	left alone. Returns what it opened, skipped, and could not open.
	"""
	frappe.only_for(("Academics User", "Education Manager", "System Manager"))

	if isinstance(courses, str):
		courses = frappe.parse_json(courses)
	if not courses:
		courses = frappe.get_all(
			"Course Mark Scheme",
			filters={"academic_year": academic_year, "docstatus": 1},
			pluck="course",
			limit_page_length=0,
		)

	created, skipped, problems = [], [], []

	for course in courses:
		if frappe.db.exists(
			"Course Mark Sheet",
			{
				"course": course,
				"academic_term": academic_term,
				"sitting": sitting,
				"docstatus": ["<", 2],
			},
		):
			skipped.append(course)
			continue

		sheet = frappe.get_doc(
			{
				"doctype": "Course Mark Sheet",
				"course": course,
				"academic_year": academic_year,
				"academic_term": academic_term,
				"sitting": sitting,
				"workflow_state": AWAITING_ENTRY,
			}
		)
		try:
			# Behind a savepoint, because `frappe.throw` unwinds the call but not
			# the writes already made. Without it a course whose entries would not
			# generate left its empty sheet behind, committed — and the skip check
			# above then matched that sheet on every later run, so the course could
			# never be generated again and was reported as skipped rather than as
			# the problem it was.
			frappe.db.savepoint("generate_sheet")
			sheet.insert()
			sheet.generate_entries()
		except frappe.ValidationError as error:
			frappe.db.rollback(save_point="generate_sheet")
			problems.append({"course": course, "reason": str(error)})
			continue

		created.append(sheet.name)

	return {"created": created, "skipped": skipped, "problems": problems}
