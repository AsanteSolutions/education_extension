# Copyright (c) 2026, Asante Solutions and contributors
# For license information, please see license.txt

import json
import re
from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP

import frappe
from frappe.utils.pdf import get_pdf
from frappe.model.document import Document
from frappe.www.printview import get_letter_head

# The progress report is issued for a single qualification, so these are fixed.
QUALIFICATION_NAME = "DIPLOMA IN ANIMAL HEALTH"
QUALIFICATION_ID = "90911"

# Assessment group for the supplementary (re-sit) exam. Handled separately from
# the regular marks, mirroring the portal Grades page.
SUPP_GROUP = "Supplementary Exam"

# An aegrotat (illness/absence) sitting moves the report onto the AEGROTAT issue
# date. What counts as one is `marking.sitting_of`'s to say — it reads both the
# sitting on the mark and the older AEGRO-prefixed group name, and a second
# opinion here is how this came to recognise only the latter.

# The "Issue Date For" options on Progress Report Issue Date. Standard is a normal
# marks run; the rest apply on top of it when the report carries a supplementary
# sitting, an aegrotat sitting, or remarked results.
ISSUE_DATE_STANDARD = "Standard"
ISSUE_DATE_SUPPLEMENTARY = "Supplementary"
ISSUE_DATE_REMARKING = "Remarking"
ISSUE_DATE_AEGROTAT = "AEGROTAT"

# The semester mark on its own, released before the exams are marked so a
# student can see what they are carrying into the exam room. Called DP on the
# portal and the semester mark on the printed report; both are this.
#
# Deliberately not one of the kinds `_issue_date_kinds` returns. Those pick the
# Date of Issue stamped on the printed report, and this release says nothing
# about when the report was issued -- adding it there would redate every
# student's report the moment semester marks went out.
ISSUE_DATE_SEMESTER_MARK = "Semester Mark"

# Which sittings a course is examined and assessed on. These are the exceptions
# to the standard shape (two tests, two assignments, a practical test, and theory,
# practical and oral papers); a course code absent from a set follows the standard.
# Module-level so Course Mark Scheme can generate the equivalent scheme rows from
# them instead of keeping a second copy.
NO_PRAC_OR_ORAL_EXAM = {"OCAH1101", "ANH2305", "AEC2301", "ANH3503", "AEC2302", "ANH3507", "ANH3506"}
NO_PRAC_TEST = {"OCAH1101", "ANH2305", "AEC2301", "AEC2302", "ANH3507", "ANH2404"}
NO_ORAL_EXAM = {"CLT1101"}


class StudentProgressReport(Document):
	pass


@frappe.whitelist()
def term_to_report(student):
	"""The academic year and term to fill in when a student is picked: the
	newest term whose results have been released, or the newest term where none
	have.

	The form used to ask the education app's `get_current_enrollment`, which
	answers with the *oldest* enrolment in a year that has not ended. From the
	second semester on that is the first semester, so every report defaulted to
	results printed months before; it also counted drafts and cancelled
	enrolments, and found nothing for a student whose last year is over.

	Released means the results themselves. The semester mark going out early is
	not enough: this report prints final marks, and a term with only its
	semester mark out would print a page of dashes.
	"""
	frappe.has_permission("Student Progress Report", ptype="read", throw=True)

	from education_extension.education_extension.doctype.progress_report_issue_date.progress_report_issue_date import (
		latest_released_term,
	)

	term = latest_released_term(student, (ISSUE_DATE_STANDARD,))
	if not term:
		return None
	return frappe._dict(
		academic_year=term.academic_year,
		academic_term=term.academic_term,
		student_name=frappe.db.get_value("Student", student, "student_name"),
	)

@frappe.whitelist()
def preview_progress_report(doc):
    # Whitelisting opens an endpoint to every logged-in user; it does not apply
    # the doctype's own permissions. This one names its student in its argument
    # and reads through `frappe.get_all`, which ignores permissions by design, so
    # without this check posting somebody else's student id returned their whole
    # record -- marks, ID number and remarks -- as a PDF. That went around the
    # User Permission confinement in `student_permissions` and around the
    # `is_released` gate the portal is held to, in one request.
    #
    # Checked against the doctype rather than a role list of its own, because the
    # form that calls this is that doctype: whoever may open the tool may use it,
    # and the two cannot drift apart.
    frappe.has_permission("Student Progress Report", ptype="read", throw=True)

    # `doc` arrives as a JSON string from the desk form; tolerate an already-parsed
    # dict so the endpoint also works when called with a JSON request body.
    doc = frappe._dict(json.loads(doc) if isinstance(doc, str) else doc)
    # Marked from the course's Course Mark Scheme where it has one, and from
    # the calculation below where it does not. Imported here rather than at the
    # top because marking reads that fallback calculation from this module.
    from education_extension.education_extension.marking import final_marks

    results = final_marks(doc.student, doc.academic_year, doc.academic_term)
    courses = results.keys() if results else []
    results_remarks = get_academic_remarks(doc)
    supplementary = get_supplementary_results(doc)
    supplementary_remarks = get_supplementary_remarks(doc)
    # Modules are printed one table per programme semester, ascending; the
    # course -> semester lookup is shared by both sittings.
    course_semesters = get_course_semesters(doc)
    result_groups = group_by_semester(results, doc, course_semesters)
    supplementary_groups = group_by_semester(supplementary, doc, course_semesters)
    issue_date = get_issue_date(doc, supplementary, supplementary_remarks)
    # Footer stamp: when this PDF was generated, as opposed to when the marks were
    # issued.
    print_date = frappe.utils.getdate(frappe.utils.nowdate())
    letterhead, letterhead_is_image = get_report_letterhead(doc)
    signature_settings = frappe.get_single("Student Progress Report Settings")
    signature_one_name = signature_settings.signature_one_name
    signature_one_role = signature_settings.signature_one_role
    signature_one = signature_settings.signature_one
    signature_two_name = signature_settings.signature_two_name
    signature_two_role = signature_settings.signature_two_role
    signature_two = signature_settings.signature_two
    html = frappe.render_template(
		"education_extension/education_extension/doctype/student_progress_report/student_progress_report_template.html",
		{"doc": doc, "results": results, "courses": courses, "letterhead": letterhead,
		"letterhead_is_image": letterhead_is_image,
   		"add_letterhead": doc.add_letterhead if doc.add_letterhead else False,
		"qualification": QUALIFICATION_NAME, "qualification_id": QUALIFICATION_ID,
		"identity_number": get_identity_number(doc), "year_label": get_year_label(doc),
		"issue_date": issue_date, "print_date": print_date,
		"expected_completion": get_expected_completion(doc),
		"results_remarks": results_remarks, "result_groups": result_groups,
		"supplementary": supplementary, "supplementary_remarks": supplementary_remarks,
		"supplementary_groups": supplementary_groups,
		"signature_one_name": signature_one_name, "signature_one_role": signature_one_role, "signature_one": signature_one,
		"signature_two_name": signature_two_name, "signature_two_role": signature_two_role, "signature_two": signature_two},

	)

    final_template = frappe.render_template("frappe/www/printview.html", {"body": html, "title": "Progress Report"})

    # Streamed straight back as PDF bytes; the desk form fetches this as a blob and
    # saves it under the filename set here.
    frappe.response.filename = "Progress Report - {0}.pdf".format(
        _filename_for(doc.student)
    )
    frappe.response.filecontent = get_pdf(final_template)
    frappe.response.type = "pdf"


def _filename_for(student):
    """The student's name, as the record holds it and fit for a header.

    Read rather than taken from the request, which also carries a
    `student_name`: it ends up in a Content-Disposition header, and a caller
    should not be choosing what goes there. Only the characters that would break
    the header or walk a path are dropped, so an O'Brien stays an O'Brien.
    """
    name = frappe.db.get_value("Student", student, "student_name") or student or ""
    return re.sub(r'[\r\n"\\/;]', "", name).strip() or "Student"


def get_report_letterhead(doc):
	"""The letterhead to print, as HTML, and whether it is a plain image.

	The one picked on the form, or the Letter Head marked default when none is.
	It used to be the default every time: `get_letter_head` looks for
	`doc.letter_head`, and this form's field is `letterhead`, so the pick was
	never seen.

	Rendered the way Frappe's own print view renders one, because a Letter Head
	can be a template -- ERPNext's Company letterheads read the logo and address
	off `doc.company`. Inserted unrendered, the browser fetched an image at the
	literal `{{ ... }}` and the PDF failed on a broken link. A report belongs to
	no company of its own, so the letterhead is shown the default one.

	Whether it is an image matters to the template: TARDI's letterhead is one
	full-width picture sized by its width, and that sizing would stretch the
	logo inside an HTML letterhead across the page.
	"""
	if not doc.add_letterhead:
		return None, False

	name = doc.letterhead or frappe.db.get_value("Letter Head", {"is_default": 1})
	letter_head = frappe._dict(get_letter_head(doc, False, name) or {})
	if not letter_head.content:
		return None, False

	context = frappe._dict(doc)
	if not context.get("company"):
		context.company = frappe.defaults.get_global_default("company")

	content = frappe.render_template(letter_head.content, {"doc": context})
	if letter_head.custom_css:
		content += f"<style>{letter_head.custom_css}</style>"

	return content, frappe.db.get_value("Letter Head", name, "source") == "Image"


def get_identity_number(doc):
	"""The student's national ID, stored on the Student as a custom field."""
	if not doc.student:
		return ""
	return frappe.db.get_value("Student", doc.student, "custom_id_number") or ""


def _to_roman(n):
	numerals = [
		(1000, "M"), (900, "CM"), (500, "D"), (400, "CD"), (100, "C"),
		(90, "XC"), (50, "L"), (40, "XL"), (10, "X"), (9, "IX"),
		(5, "V"), (4, "IV"), (1, "I"),
	]
	result = ""
	for value, symbol in numerals:
		while n >= value:
			result += symbol
			n -= value
	return result


def _program_semester(program):
	"""Extract the trailing semester number from a programme name such as
	'Diploma in Animal Health Semester 3'. Returns None if none is found."""
	if not program:
		return None
	match = re.search(r"(\d+)\s*$", program)
	return int(match.group(1)) if match else None


def _highest_semester(doc):
	"""The highest programme semester (1..6) the student is enrolled in for this
	term. A student may hold several enrolments in the same term (e.g. a second
	year repeating first-year modules is in both Semester 1 and Semester 2), so
	the report uses the highest. Returns None if none can be determined."""
	enrollments = frappe.get_all(
		"Program Enrollment",
		fields=["program"],
		filters={
			"student": doc.student,
			"academic_year": doc.academic_year,
			"academic_term": doc.academic_term,
			"docstatus": 1,
		},
	)

	semesters = [
		s for s in (_program_semester(e.program) for e in enrollments) if s is not None
	]
	return max(semesters) if semesters else None


def _semester_label(semester):
	"""Heading for an overall semester number (1..6), e.g. 4 -> "YEAR II SEMESTER
	II": the year is ceil(semester / 2) and the semester is shown per-year (I or
	II), not as the overall number."""
	year = (semester + 1) // 2
	semester_in_year = 1 if semester % 2 else 2
	return "YEAR {} SEMESTER {}".format(_to_roman(year), _to_roman(semester_in_year))


def get_year_label(doc):
	"""Build the "YEAR II SEMESTER III" heading from the student's enrolled
	programme. The Diploma in Animal Health is split into six per-semester
	programmes named "Diploma in Animal Health Semester X" (X = 1..6)."""
	semester = _highest_semester(doc)
	if semester is None:
		return ""
	return _semester_label(semester)


def get_course_semesters(doc):
	"""Map each course to the programme semester (1..6) it belongs to, so the
	report can print one marks table per semester. The curriculum (Program Course
	on each "... Semester X" programme) provides the base mapping; the student's
	own enrolments for this term override it, which is what places a repeated
	module under the semester it is actually being repeated in."""
	semesters = {}

	for row in frappe.get_all(
		"Program Course",
		fields=["course", "parent"],
		filters={"parenttype": "Program"},
	):
		semester = _program_semester(row.parent)
		if semester is None:
			continue
		# A module listed by several programmes is attributed to the earliest.
		current = semesters.get(row.course)
		if current is None or semester < current:
			semesters[row.course] = semester

	enrollments = frappe.get_all(
		"Program Enrollment",
		fields=["name", "program"],
		filters={
			"student": doc.student,
			"academic_year": doc.academic_year,
			"academic_term": doc.academic_term,
			"docstatus": 1,
		},
	)
	enrollment_semester = {e.name: _program_semester(e.program) for e in enrollments}
	if enrollment_semester:
		for row in frappe.get_all(
			"Program Enrollment Course",
			fields=["course", "parent"],
			filters={
				"parent": ["in", list(enrollment_semester)],
				"parenttype": "Program Enrollment",
			},
		):
			semester = enrollment_semester.get(row.parent)
			if semester is not None:
				semesters[row.course] = semester

	return semesters


def group_by_semester(rows, doc, course_semesters=None):
	"""Split a { course: mark } dict into one group per programme semester, in
	ascending semester order, as [{"semester", "label", "rows"}]. Courses within a
	group are sorted by code. Courses whose semester cannot be determined are
	collected into a final group headed by the report's own year/term label."""
	if not rows:
		return []

	if course_semesters is None:
		course_semesters = get_course_semesters(doc)

	grouped = defaultdict(dict)
	for course in sorted(rows):
		grouped[course_semesters.get(course)][course] = rows[course]

	# Only the unknown-semester group needs the report-wide heading, and resolving
	# it costs a query, so look it up only when there is such a group.
	fallback_label = (get_year_label(doc) or doc.academic_term or "") if None in grouped else ""
	# `None` (unknown semester) sorts after the numbered semesters.
	return [
		{
			"semester": semester,
			"label": _semester_label(semester) if semester is not None else fallback_label,
			"rows": grouped[semester],
		}
		for semester in sorted(grouped, key=lambda s: (s is None, s))
	]


def _academic_year_start(doc):
	"""Starting calendar year of the report's academic year, used as the base for
	the expected-completion calculation. Prefers the Academic Year's
	year_start_date, falls back to a 4-digit year in its name, then to today."""
	if doc.academic_year:
		start = frappe.db.get_value("Academic Year", doc.academic_year, "year_start_date")
		if start:
			return frappe.utils.getdate(start).year
		match = re.search(r"(\d{4})", doc.academic_year)
		if match:
			return int(match.group(1))
	return frappe.utils.getdate(frappe.utils.nowdate()).year


def get_expected_completion(doc):
	"""Expected year of completion, based on the highest enrolled semester and
	anchored to the report's academic year: Semester 5/6 -> that year,
	Semester 3/4 -> the next year, Semester 1/2 -> the year after that.
	Equivalently: academic_year_start + (3 - academic_year_number), where the
	academic year number is ceil(semester / 2)."""
	semester = _highest_semester(doc)
	if semester is None:
		return ""

	year = (semester + 1) // 2  # 1, 2 or 3
	return str(_academic_year_start(doc) + (3 - year))


def get_results(doc):
	# Get the student results based on the provided doc data
	# Implement your logic here to fetch and process the results
	# For example, you might query the database for the student's grades, attendance, etc.
	# Return the results in a suitable format (e.g., a dictionary or list)

	results = frappe.get_all(
		"Assessment Result",
		# The sitting is read by `_assessment_field`, so leaving it out here
		# blinded the only caller — `compare_with_legacy` — to the distinction
		# between a paper and the aegrotat that stood in for it. It would then
		# report a disagreement with the scheme calculation that was an artefact
		# of the comparison rather than of either calculation, on the tool whose
		# whole job is deciding whether the two agree.
		fields=["course", "assessment_group", "custom_sitting as sitting", "total_score"],
		filters={
			"student": doc.student,
			"academic_term": doc.academic_term,
			# Supplementary Exam is surfaced separately; keep it out of the DP /
			# final-mark computation (same as the portal Grades page). One carried
			# on the sitting field rather than in the group's name slips past this
			# filter, and `_assessment_field` drops it instead.
			"assessment_group": ["!=", SUPP_GROUP],
			"docstatus": 1,
		},
	)
	return results


def get_supplementary_results(doc):
	"""Supplementary exam mark per course, as a percentage. Keyed by course.

	Read through `marking`, which is where the rest of this report's marks come
	from, so the printed document and the portal cannot disagree about the same
	re-sit. Two ways they did:

	A supplementary marked on an approved Course Mark Sheet was invisible here.
	This looked only at Assessment Result, so the PDF printed no supplementary
	row at all for a re-sit the Course Results report and the portal both showed
	a mark for — and `_issue_date_kinds` reads the same empty result, so the
	report also came out on the Standard issue date instead of the Supplementary
	one. `marking._supplementary_marks` was fixed for exactly this; this copy
	was left behind.

	And the score was printed as though it were already a percentage. A
	supplementary marked 45 out of 50 printed as 45% while the portal showed 90%,
	because `score_ratio` is what turns a mark into a percentage and this did not
	use it.

	Imported inside the function because `marking` reads this module's fallback
	calculation, the same reason `preview_progress_report` imports it where it
	does.
	"""
	from education_extension.education_extension.marking import (
		NO_MARK,
		_supplementary_for,
		get_assessment_results,
	)

	marks = {}
	for course, results in get_assessment_results(doc.student, doc.academic_term).items():
		mark = _supplementary_for(results)
		if mark != NO_MARK:
			marks[course] = mark

	return marks


def get_academic_remarks(doc):
	"""Stored remark per course, from the Academic Remark doctype. Keyed by course.
	The report shows only stored remarks (it never derives them from the mark)."""
	rows = frappe.get_all(
		"Academic Remark",
		fields=["course", "remark"],
		filters={
			"student": doc.student,
			"academic_term": doc.academic_term,
			"docstatus": 1,
		},
	)
	return {r.course: r.remark for r in rows if r.remark}


def get_supplementary_remarks(doc):
	"""Stored supplementary remark per course, from the Supplementary Academic
	Remark doctype (whose remark field is named `supp_remark`). Keyed by course."""
	rows = frappe.get_all(
		"Supplementary Academic Remark",
		fields=["course", "supp_remark"],
		filters={
			"student": doc.student,
			"academic_term": doc.academic_term,
			"docstatus": 1,
		},
	)
	return {r.course: r.supp_remark for r in rows if r.supp_remark}


def _has_aegrotat_result(doc):
	"""True when the term's marks include an aegrotat (illness/absence) sitting.

	Read through `marking` for the same two reasons `get_supplementary_results`
	is. An approved Course Mark Sheet is the record for the marks it carries and
	is not an Assessment Result, so querying that doctype alone missed an
	aegrotat marked on a sheet entirely. And the sitting is a field on the mark
	now; the AEGRO-prefixed group name is the convention it replaced. Matching
	only the name missed every aegrotat recorded the way the form asks for it,
	and the report came out on the Standard issue date.

	`sitting_of` is what reconciles the two, so this asks it rather than asking
	again here and getting a third answer.
	"""
	from education_extension.education_extension.marking import (
		AEGROTAT,
		get_assessment_results,
		sitting_of,
	)

	for results in get_assessment_results(doc.student, doc.academic_term).values():
		if any(sitting_of(result)[1] == AEGROTAT for result in results):
			return True

	return False


def _has_remarked_result(doc):
	"""True when something for the term has been marked again.

	A Mark Change says so outright. Before that document existed the only trace
	was an amendment — correcting a submitted document in Frappe means cancelling
	and amending it — so both still count.

	The same three doctypes `_last_marks_change` reads, and for the same reason:
	a supplementary comment that was amended is a remarked result exactly as a
	main one is, and leaving it out dated the report as though it had never been
	looked at again."""
	from education_extension.education_extension.doctype.mark_change.mark_change import (
		has_remark_changes,
	)

	if has_remark_changes(doc.student, doc.academic_term):
		return True

	for doctype in ("Assessment Result", "Academic Remark", "Supplementary Academic Remark"):
		if frappe.get_all(
			doctype,
			filters={
				"student": doc.student,
				"academic_term": doc.academic_term,
				"amended_from": ["is", "set"],
				"docstatus": 1,
			},
			limit=1,
		):
			return True
	return False


def _issue_date_kinds(doc, supplementary=None, supplementary_remarks=None):
	"""The "Issue Date For" kinds this report falls under. Standard always applies
	— the report always carries the term's normal marks — and the others are added
	on top when the report also carries a supplementary sitting, an aegrotat
	sitting, or results that have been remarked."""
	kinds = [ISSUE_DATE_STANDARD]

	if supplementary is None:
		supplementary = get_supplementary_results(doc)
	if supplementary_remarks is None:
		supplementary_remarks = get_supplementary_remarks(doc)
	if supplementary or supplementary_remarks:
		kinds.append(ISSUE_DATE_SUPPLEMENTARY)

	if _has_aegrotat_result(doc):
		kinds.append(ISSUE_DATE_AEGROTAT)

	if _has_remarked_result(doc):
		kinds.append(ISSUE_DATE_REMARKING)

	return kinds


def get_issue_date(doc, supplementary=None, supplementary_remarks=None):
	"""The date printed as the report's "Date of Issue".

	Taken from the submitted Progress Report Issue Date records for the report's
	academic year and term, limited to the kinds this report falls under (see
	_issue_date_kinds). The latest of those is used, since the report is only
	issued once the last of those sittings has been dealt with.

	With no such record on file, it falls back to when the marks were last
	touched: the latest modification across the student's results and remarks."""
	kinds = _issue_date_kinds(doc, supplementary, supplementary_remarks)

	rows = frappe.get_all(
		"Progress Report Issue Date",
		fields=["issue_date"],
		filters={
			"academic_year": doc.academic_year,
			"academic_term": doc.academic_term,
			# "" catches a record left on no kind at all, which is a Standard run.
			"issue_date_for": ["in", kinds + [""]],
			"docstatus": 1,
		},
		order_by="issue_date desc",
		limit=1,
	)
	if rows and rows[0].issue_date:
		return frappe.utils.getdate(rows[0].issue_date)

	return _last_marks_change(doc) or frappe.utils.getdate(frappe.utils.nowdate())


def _last_marks_change(doc):
	"""When the student's marks for the term were last touched: the latest
	`modified` across their results and remarks. None if they have neither, which
	only happens on a report with nothing on it."""
	latest = None
	for doctype in ("Assessment Result", "Academic Remark", "Supplementary Academic Remark"):
		rows = frappe.get_all(
			doctype,
			fields=["modified"],
			filters={
				"student": doc.student,
				"academic_term": doc.academic_term,
				"docstatus": 1,
			},
			order_by="modified desc",
			limit=1,
		)
		if rows and rows[0].modified and (latest is None or rows[0].modified > latest):
			latest = rows[0].modified

	return frappe.utils.getdate(latest) if latest else None

def round_half_up(value):
    return str(int(Decimal(str(value)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)))

def _assessment_field(result, group_to_field):
	"""The score field a mark belongs to, as (field, is_aegrotat).

	(None, False) for a mark that takes no part in the final mark, such as the
	supplementary exam.

	The sitting comes from `marking.sitting_of`, which is what every other reader
	uses. A sitting is carried on the mark in `custom_sitting`; only where that
	says Main does the assessment group's name decide, because an aegrotat paper
	entered on the standard Assessment Result form is named "AEGRO Theory Exam"
	and has no sitting set — nothing on that form prompts for one.

	Reading only the name, as this did, meant an aegrotat whose sitting field
	said so but whose group was the plain "Theory Exam" could not be told apart
	from the paper it stood in for: both landed on the same field, and with no
	ordering on the query behind them, whichever arrived last won. A student
	excused an exam could have the mark they were excused from count instead.

	Imported inside the function because `marking` reads this module's fallback
	calculation; the same reason `preview_progress_report` imports it where it
	does. It resolves through `sys.modules` after the first call, which is what
	makes that affordable in a loop.
	"""
	from education_extension.education_extension.marking import (
		AEGROTAT,
		SUPPLEMENTARY,
		sitting_of,
	)

	group, sitting = sitting_of(result)
	if sitting == SUPPLEMENTARY:
		# Reported in a column of its own and never folded into the final mark,
		# the same rule `resolve_results` applies on the scheme path.
		return None, False

	field = group_to_field.get(group)
	if not field:
		# Matched without regard to case, so a group recorded as "theory exam"
		# still counts towards "Theory Exam" rather than going missing — which is
		# what `calculate_course_mark` does on the other path.
		folded = group.casefold()
		field = next(
			(value for name, value in group_to_field.items() if name.casefold() == folded),
			None,
		)

	if not field:
		return None, False

	return field, sitting == AEGROTAT


def calculate_final_results(results):
    """Final mark per course, keyed by course code, in the form the report prints:
    "-" until both the DP and the exam components are complete."""
    return {
        course: format_legacy_mark(marks)
        for course, marks in calculate_final_results_detailed(results).items()
    }


def format_legacy_mark(marks):
    return (
        round_half_up(marks["final_mark"])
        if marks["dp_complete"] and marks["exams_complete"]
        else "-"
    )


def calculate_final_results_detailed(results):
    """The calculation in full: DP, final mark and both completeness flags per
    course, worked out from the weightings written into this module.

    This is the fallback for a course that has no Course Mark Scheme yet, which
    is why it reports the DP rather than only the final mark — an unconverted
    course still has to show one on the portal."""

    NUMBER_OF_ASSIGNMENTS = 2
    NUMBER_OF_TESTS = 2

    group_to_field = {
        "Assignment 1": "assignment_1",
        "Assignment 2": "assignment_2",
        "Test 1": "test_1",
        "Test 2": "test_2",
        "Practical Test": "practical_test",
        "Theory Exam": "theory_exam",
        "Practical Exam": "practical_exam",
        "Oral Exam": "oral_exam",
    }

    # Group the flat assessment results by course
    courses = defaultdict(list)
    for d in results:
        courses[d["course"]].append(d)

    final_results = {}

    for course, course_results in courses.items():
        is_no_prac_or_oral = any(c in course for c in NO_PRAC_OR_ORAL_EXAM)
        is_no_oral = any(c in course for c in NO_ORAL_EXAM)
        is_no_prac_test = any(c in course for c in NO_PRAC_TEST)

        scores = {field: None for field in group_to_field.values()}
        aegrotat_fields = set()
        for sr in course_results:
            field, is_aegrotat = _assessment_field(sr, group_to_field)
            if not field or sr["total_score"] is None:
                continue
            # An aegrotat sitting replaces the one it stands in for, so it keeps the
            # field if both were captured.
            if field in aegrotat_fields and not is_aegrotat:
                continue
            scores[field] = float(sr["total_score"])
            if is_aegrotat:
                aegrotat_fields.add(field)

        # ---- DP (continuous assessment, worth 50% of the final mark) ----
        if is_no_prac_test:
            test_w, assign_w, prac_w = 30.0, 20.0, 0.0
        else:
            test_w, assign_w, prac_w = 15.0, 10.0, 50.0  # 30/20 * 0.5, plus practical

        dp = 0.0
        for key in ("test_1", "test_2"):
            if scores[key] is not None:
                dp += (scores[key] / 100.0) * test_w
        for key in ("assignment_1", "assignment_2"):
            if scores[key] is not None:
                dp += (scores[key] / 100.0) * assign_w
        if not is_no_prac_test and scores["practical_test"] is not None:
            dp += (scores["practical_test"] / 100.0) * prac_w

        tests_done = sum(scores[k] is not None for k in ("test_1", "test_2"))
        assigns_done = sum(scores[k] is not None for k in ("assignment_1", "assignment_2"))
        prac_done = is_no_prac_test or scores["practical_test"] is not None
        dp_complete = (
            tests_done == NUMBER_OF_TESTS
            and assigns_done == NUMBER_OF_ASSIGNMENTS
            and prac_done
        )

        # ---- Exam portion (worth 50% of the final mark) ----
        theory = scores["theory_exam"]
        prac = scores["practical_exam"]
        oral = scores["oral_exam"]

        exam_mark = 0.0
        if is_no_prac_or_oral:
            if theory is not None:
                exam_mark += (theory / 100.0) * 50.0
            exams_complete = theory is not None
        elif is_no_oral:
            if theory is not None:
                exam_mark += (theory / 100.0) * 40.0 * 0.5
            if prac is not None:
                exam_mark += (prac / 100.0) * 60.0 * 0.5
            exams_complete = theory is not None and prac is not None
        else:
            if theory is not None:
                exam_mark += (theory / 100.0) * 40.0 * 0.5
            if prac is not None:
                exam_mark += (prac / 100.0) * 50.0 * 0.5
            if oral is not None:
                exam_mark += (oral / 100.0) * 10.0 * 0.5
            exams_complete = theory is not None and prac is not None and oral is not None

        final_results[course] = {
            "dp": dp,
            "final_mark": exam_mark + dp * 0.5,
            "dp_complete": dp_complete,
            "exams_complete": exams_complete,
        }

    return final_results