# Copyright (c) 2026, Asante Solutions and contributors
# For license information, please see license.txt

"""Mark calculation driven by a course's Course Mark Scheme.

The one place a final mark is worked out. It replaces the weightings written into
`marks.js` and `calculate_final_results`, which is why it also carries the tools
to prove it agrees with them: nothing should point at this until
`compare_with_legacy` comes back clean for a real term.

A course with no submitted scheme is not computed here at all — callers fall back
to the legacy calculation, which is what lets a term convert on its own.
"""

import re

import frappe
from frappe import _
from frappe.utils import sbool

from education_extension.education_extension.doctype.course_mark_scheme.course_mark_scheme import (
	COURSEWORK,
	get_scheme,
)
from education_extension.education_extension.doctype.student_progress_report.student_progress_report import (
	ISSUE_DATE_STANDARD,
	ISSUE_DATE_SEMESTER_MARK,
	ISSUE_DATE_SUPPLEMENTARY,
	SUPP_GROUP,
	calculate_final_results,
	calculate_final_results_detailed,
	get_results,
	round_half_up,
)

# Which sitting a mark comes from. Carried on the mark itself rather than read
# out of the assessment group's name.
MAIN = "Main"
SUPPLEMENTARY = "Supplementary"
AEGROTAT = "Aegrotat"

# The naming convention the sitting field replaced: an aegrotat paper was the
# normal group prefixed with AEGRO. Still read, because a mark can be recorded
# against one of those groups through the standard Assessment Result form, where
# nothing prompts for the sitting.
AEGROTAT_PREFIX = re.compile(r"^AEGRO(?:TAT)?[\s_-]*", re.IGNORECASE)

# What a mark that cannot be worked out yet is shown as. A dash rather than a
# zero, which would read as a mark of nought.
NO_MARK = "-"

# The highest final mark a module run under special dispensation can award.
# Set per sheet (`special_dispensation` on a main Course Mark Sheet) and carried
# on each mark that sheet contributes, so every reader -- portal, printed
# report, Course Results, the sheet's own review -- caps the same way without
# asking the sheet.
SPECIAL_DISPENSATION_CAP = 50.0


def sitting_of(result):
	"""What a mark counts towards, as (assessment, sitting).

	The sitting comes from the mark. Where it says Main but the assessment group
	is named the old way, the name is believed instead — otherwise an aegrotat
	paper entered on the standard form would quietly count as nothing.
	"""
	group = (result.get("assessment_group") or "").strip()
	sitting = result.get("sitting") or MAIN

	if sitting == MAIN:
		if AEGROTAT_PREFIX.match(group):
			return AEGROTAT_PREFIX.sub("", group, count=1), AEGROTAT
		if group == SUPP_GROUP:
			return group, SUPPLEMENTARY
	elif sitting == AEGROTAT:
		# An aegrotat mark that still carries the old name stands in for the
		# assessment the name points at.
		group = AEGROTAT_PREFIX.sub("", group, count=1)

	return group, sitting


def resolve_results(results):
	"""One result per assessment, keyed by group.

	The supplementary exam is reported on its own and takes no part in the mark.
	An aegrotat sitting displaces the main one for the same assessment, in either
	order, because the student sat it in place of the original. Among results of
	the same kind the first is kept.
	"""
	resolved = {}

	for result in results:
		group, sitting = sitting_of(result)
		if sitting == SUPPLEMENTARY:
			continue

		is_aegrotat = sitting == AEGROTAT
		kept = resolved.get(group)
		if kept and not (is_aegrotat and not kept["is_aegrotat"]):
			continue
		resolved[group] = {"result": result, "is_aegrotat": is_aegrotat}

	return {group: kept["result"] for group, kept in resolved.items()}


# What a mark is out of when nothing says. `maximum_score` is an optional Float,
# so a mark captured without one holds a 0 rather than a blank — and a mark out
# of nought is not a mark anybody can be awarded. Reading it as a percentage is
# what the legacy calculation did with every mark, and what the rest of this app
# already does: `course_mark_sheet` and `mark_change` both say `or 100`.
ASSUMED_MAXIMUM = 100


def score_ratio(result):
	"""A result's score as a fraction of its maximum, or None when unmarked.

	Unmarked means no score. A score with no maximum recorded against it is still
	a mark, and is read out of 100 rather than thrown away.

	Returning None for one made `calculate_course_mark` count the assessment as
	missing, so submitting a scheme for the course turned a mark the legacy
	calculation had been showing all along into a dash — permanently, since
	nothing about the student or the marking could clear it, and nothing on the
	row said it was the maximum that was absent rather than the mark.
	"""
	score = result.get("total_score")
	if score is None:
		return None
	return float(score) / float(result.get("maximum_score") or ASSUMED_MAXIMUM)


def calculate_course_mark(criteria, results):
	"""The DP and final mark for one course, from its scheme and its results.

	`criteria` is the scheme's rows — anything with assessment_group, component,
	weightage, subminimum and is_required. `results` is that course's Assessment
	Results as dicts.

	Pure, so it can be checked without a site. Returns raw numbers plus the
	completeness flags; formatting and the decision to show a dash belong to the
	caller. `final_mark` is only meaningful once both flags are true.
	"""
	resolved = resolve_results(results)
	# Matched without regard to case, so a group recorded as "theory exam" still
	# counts towards a scheme row named "Theory Exam" rather than going missing.
	by_name = {group.casefold(): group for group in resolved}
	matched = set()

	# The weight this student is actually being marked out of, which is not the
	# scheme's total where a row was offered and not taken. See below.
	coursework_weightage = 0.0
	total_weightage = 0.0
	# Whether anything was taken out of play, which is the only case the final
	# mark has to be rescaled for. See below.
	taken_out_of_play = False
	coursework_earned = 0.0
	examination_earned = 0.0
	missing = []
	failed_subminima = []
	unmarked = []

	for row in criteria:
		group = _field(row, "assessment_group")
		key = by_name.get((group or "").casefold())
		if key:
			matched.add(key)
		result = resolved.get(key) if key else None
		ratio = score_ratio(result) if result else None
		weightage = _weightage(row)
		is_coursework = _component(row) == COURSEWORK

		if ratio is None:
			if result is not None:
				unmarked.append(group)

			if not _field(row, "is_required", default=1):
				# Offered and not taken, so it was never part of what this student
				# was marked out of. Leaving its weight in the denominator was how
				# an optional assessment quietly cost a student the marks it was
				# worth: nothing went in `missing`, so the mark was published as
				# complete, and a student with full marks on everything they did
				# sit still came out short by exactly that weighting.
				taken_out_of_play = True
				continue

			# Required and not marked. The weight stays, because it is still owed
			# -- the mark is incomplete rather than out of less, and the flags
			# below are what say so.
			missing.append(group)
			total_weightage += weightage
			if is_coursework:
				coursework_weightage += weightage
			continue

		total_weightage += weightage
		contribution = ratio * weightage
		if is_coursework:
			coursework_weightage += weightage
			coursework_earned += contribution
		else:
			examination_earned += contribution

		subminimum = _field(row, "subminimum")
		if subminimum and ratio * 100 < float(subminimum):
			failed_subminima.append(group)

	# The DP is printed out of 100 rather than as its share of the final mark.
	dp = (coursework_earned / coursework_weightage * 100) if coursework_weightage else 0.0

	missing_coursework = [
		_field(row, "assessment_group")
		for row in criteria
		if _component(row) == COURSEWORK and _field(row, "assessment_group") in missing
	]
	missing_examination = [group for group in missing if group not in missing_coursework]

	# Out of the weight actually in play, but only where that is not the whole
	# scheme. A scheme is validated to total 100, so dividing by it and
	# multiplying back would be the same number in arithmetic and is not the same
	# number in floating point: `57.5 / 100.0 * 100` is 57.499999999999993, which
	# rounds to 57 where 57.5 rounds to 58. Two students' marks moved by one on
	# this site before the guard went in, and a comparison that rounded to six
	# decimals before checking did not notice.
	earned = coursework_earned + examination_earned
	final_mark = (
		earned / total_weightage * 100 if (taken_out_of_play and total_weightage) else earned
	)

	return apply_special_dispensation(
		{
			"dp": dp,
			"final_mark": final_mark,
			"dp_complete": not missing_coursework,
			"exams_complete": not missing_examination,
			"missing": missing,
			"unmarked": unmarked,
			"failed_subminima": failed_subminima,
			# Groups the student has a mark for that the scheme does not weight. They
			# contribute nothing, and are surfaced rather than silently dropped.
			"unscheduled": sorted(set(resolved) - matched),
		},
		results,
	)


def apply_special_dispensation(computed, results):
	"""Cap the final mark where the results come from a special dispensation run.

	The final mark only: the semester mark is what the coursework came to and
	is left alone, and so are the marks themselves. What the calculation came
	to is kept as `uncapped_final_mark`, because staff checking the sheet need
	to see what the cap took away -- students see the capped mark alone.

	Applied to the raw number, before any rounding, so 62.4 becomes 50 rather
	than 62 becoming 50 after the fact; below the cap nothing changes.
	"""
	special = any(sbool(row.get("special_dispensation")) for row in results)
	computed["special_dispensation"] = special
	computed["uncapped_final_mark"] = computed["final_mark"]
	if special and computed["final_mark"] > SPECIAL_DISPENSATION_CAP:
		computed["final_mark"] = SPECIAL_DISPENSATION_CAP
	return computed


def _field(row, name, default=None):
	"""Scheme rows arrive either as child documents or as plain dicts."""
	value = row.get(name) if isinstance(row, dict) else getattr(row, name, None)
	return default if value is None else value


def _component(row):
	return _field(row, "component", default=COURSEWORK)


def _weightage(row):
	return float(_field(row, "weightage", default=0) or 0)


# The lists calculate_course_mark reports and the legacy calculation does not.
# It answered a narrower question -- the printed report only ever needed the two
# marks and their completeness flags.
LEGACY_EMPTY_KEYS = ("missing", "unmarked", "failed_subminima", "unscheduled")


def legacy_course_marks(results):
	"""The legacy calculation, in the shape `calculate_course_mark` returns.

	Two differences are reconciled here rather than at each call site, because
	the call sites had started reconciling them one at a time and disagreeing:
	`student_marks` widened the result and `review_rows` did not, so the Course
	Results report died on any course the fallback was there to serve.

	The weightings read every score as a percentage outright, so a mark out of
	anything other than 100 is restated before it is handed over. The missing
	keys are added empty, since an absent key reads as a crash rather than as
	nothing to report.
	"""
	computed = calculate_final_results_detailed([_out_of_a_hundred(row) for row in results])

	for course, marks in computed.items():
		marks["scheme"] = None
		for key in LEGACY_EMPTY_KEYS:
			marks.setdefault(key, [])
		# The same cap as the scheme calculation. A sheet always carries a scheme,
		# but the scheme it was stamped with can be cancelled with no successor,
		# and its marks then land here.
		apply_special_dispensation(marks, [row for row in results if row.get("course") == course])

	return computed


def _out_of_a_hundred(result):
	"""A result with its score restated out of 100.

	The scheme calculation divides by the mark's own maximum; the legacy one
	assumes every mark is already a percentage. A test marked 45 out of 50 is 90,
	and was reaching the legacy weightings as 45.
	"""
	ratio = score_ratio(result)
	if ratio is None:
		return result

	return dict(result, total_score=ratio * 100, maximum_score=100)


def get_assessment_results(student, academic_term):
	"""Every mark for a student in a term, grouped by course.

	An approved Course Mark Sheet is the record for the marks it carries, which
	means one course and one sitting. Everything else comes from Assessment
	Result, so a term captured before the sheets existed still reads correctly,
	and a course marked that way keeps its main marks once a supplementary sheet
	is approved alongside them.
	"""
	results = frappe.get_all(
		"Assessment Result",
		fields=[
			"course",
			"assessment_group",
			"custom_sitting as sitting",
			"total_score",
			"maximum_score",
		],
		filters={
			"student": student,
			"academic_term": academic_term,
			"docstatus": 1,
		},
		limit_page_length=0,
	)

	by_course = {}
	for result in results:
		by_course.setdefault(result.course, []).append(dict(result))

	return _merge_sheet_marks(by_course, get_sheet_marks(student, academic_term))


def _merge_sheet_marks(stored, from_sheet):
	"""Let each sheet replace the sittings it covers, and only those.

	A sheet is the record for the marks it carries, but it carries one sitting.
	Replacing a course's marks wholesale would let a supplementary sheet answer
	for the main sitting it says nothing about, and the main marks would vanish
	-- a term marked through Assessment Result would lose its DP and final mark
	the moment one supplementary sheet was approved.

	Keyed by course or by student depending on the caller; either way a key's
	rows all belong to one course, which is what makes the sitting the only thing
	that has to be told apart.
	"""
	for key, sheet_rows in from_sheet.items():
		covered = {sitting_of(row)[1] for row in sheet_rows}
		kept = [row for row in stored.get(key, []) if sitting_of(row)[1] not in covered]
		stored[key] = kept + sheet_rows

	return stored


def _sheet_mark_rows(condition, params):
	"""Marks a sheet has signed off, with absences resolved.

	Approved means the whole sheet. Short of that, a sheet whose semester mark
	has been signed off carries its coursework and nothing else -- which is what
	lets the DP reach a student while the exam marks are still being entered.

	The component comes from the scheme the sheet was stamped with, because
	whether an absence scores zero or leaves a hole depends on which half of the
	mark the assessment belongs to -- and now also because it decides which
	marks a semester-mark signature covers.
	"""
	return frappe.db.sql(
		"""
		select entry.student, sheet.course, entry.assessment_group, entry.status,
		       entry.raw_score, entry.moderated_score, entry.maximum_score,
		       sheet.moderation_method, sheet.sitting, sheet.special_dispensation,
		       criterion.component
		from `tabCourse Mark Sheet Entry` entry
		join `tabCourse Mark Sheet` sheet on sheet.name = entry.parent
		left join `tabCourse Mark Scheme Criterion` criterion
		       on criterion.parent = sheet.mark_scheme
		      and criterion.assessment_group = entry.assessment_group
		where entry.status in ('Marked', 'Absent')
		  and (
		    sheet.docstatus = 1
		    -- The semester mark can be signed off before the exams are marked, so
		    -- a student knows what they are carrying into the exam room. Only the
		    -- coursework half travels on that signature: the exam marks are not
		    -- checked yet, and an unrecognised assessment is not coursework by
		    -- default -- it waits for the sheet to be approved like anything else.
		    --
		    -- Only on a sheet still in progress. A cancelled sheet keeps its
		    -- sign-off flag, and its amendment is given a copy of it, so without
		    -- this the coursework reached students from both and every mark was
		    -- counted twice.
		    or (sheet.docstatus = 0 and sheet.semester_mark_approved = 1
		        and criterion.component = 'Coursework')
		  )
		  and {condition}
		""".format(condition=condition),
		params,
		as_dict=True,
	)


def _sheet_mark(row):
	"""The score a sheet row contributes, or None where it contributes nothing."""
	if row.status == "Marked":
		moderated = row.moderation_method in ("Linear Scale", "Flat Adjustment")
		return row.moderated_score if moderated else row.raw_score
	# A missed coursework assessment scores nothing, because there is no
	# re-sitting for one -- only exams are sat again. A missed exam is left out
	# entirely, so the course stays incomplete until an aegrotat paper answers
	# for it.
	return 0 if row.component == COURSEWORK else None


def get_sheet_marks(student, academic_term):
	"""A student's marks from approved Course Mark Sheets, grouped by course.

	Moderation is applied here rather than by the reader: a moderated sheet
	reports the moderated score, and the raw one stays on the sheet untouched.
	"""
	by_course = {}
	for row in _sheet_mark_rows(
		"sheet.academic_term = %(academic_term)s and entry.student = %(student)s",
		{"student": student, "academic_term": academic_term},
	):
		score = _sheet_mark(row)
		if score is None:
			continue
		by_course.setdefault(row.course, []).append(
			{
				"course": row.course,
				"assessment_group": row.assessment_group,
				"sitting": row.sitting,
				"total_score": score,
				"maximum_score": row.maximum_score or 100,
				"special_dispensation": row.special_dispensation,
			}
		)
	return by_course


def get_course_marks(student, academic_year, academic_term):
	"""Every scheme-marked course for a student in a term, keyed by course.

	Courses whose scheme is missing are absent from the result entirely — the
	caller decides what to do about them, which during the changeover means
	falling back to the legacy calculation.
	"""
	marks = {}
	for course, course_results in get_assessment_results(student, academic_term).items():
		scheme = get_scheme(course, academic_year)
		if not scheme:
			continue
		marks[course] = calculate_course_mark(scheme.criteria, course_results)
		marks[course]["scheme"] = scheme.name

	return marks


def student_marks(student, academic_year, academic_term, by_course=None):
	"""The DP and final mark for every course a student has results in.

	The one entry point both the portal and the printed report read. A course
	with a submitted Course Mark Scheme is marked from it; a course without one
	falls back to the calculation whose weightings are written into
	student_progress_report, so a term converts on its own without a mode to set
	anywhere.

	Each course reports `scheme` — the scheme that produced the mark, or None
	where the legacy calculation did.

	`by_course` is the resolved marks, for a caller that needs them too; it is
	fetched here when not supplied. The portal passes its own so the term is read
	once rather than once for the marks and again for the supplementary column.
	"""
	if by_course is None:
		by_course = get_assessment_results(student, academic_term)

	marks = {}
	legacy_results = []

	for course, course_results in by_course.items():
		scheme = get_scheme(course, academic_year)
		if scheme:
			computed = calculate_course_mark(scheme.criteria, course_results)
			computed["scheme"] = scheme.name
			marks[course] = computed
		else:
			legacy_results.extend(course_results)

	if legacy_results:
		marks.update(legacy_course_marks(legacy_results))

	return marks


# The two remark doctypes are the same field under two names, one per sitting.
REMARK_FIELD = {
	"Academic Remark": "remark",
	"Supplementary Academic Remark": "supp_remark",
}


def remark_codes(doctype="Academic Remark"):
	"""The comments QA can put against a result, read off the field that stores them.

	A fixed list rather than free text: they are read off the printed report's
	legend, and a typo makes one invisible. The list is not repeated here, though.
	Frappe refuses a value outside the Select options, so a copy in Python could
	only ever agree with the field or be wrong, and wrong is quiet in both
	directions -- a code on the field but not in the copy cannot be picked, and one
	in the copy but not on the field is offered and then refused on save.
	"""
	options = frappe.get_meta(doctype).get_field(REMARK_FIELD[doctype]).options or ""
	return [code.strip() for code in options.splitlines() if code.strip()]


@frappe.whitelist()
def get_remark_codes(supplementary=0):
	"""So the QA view offers the same list the report legend explains."""
	# `sbool`, not `parse_json`: this arrives from a request, and an unticked box
	# can reach here as an empty string, which `parse_json` raises on.
	supplementary = sbool(supplementary)
	return remark_codes("Supplementary Academic Remark" if supplementary else "Academic Remark")


@frappe.whitelist()
def set_course_remark(student, course, academic_year, academic_term, comment, supplementary=0):
	"""Record QA's comment on a result: file it, replace it, or withdraw it.

	Server-side because the client cannot do it correctly: these records are
	submittable, so inserting one leaves a draft that nothing reads, writing to a
	submitted one needs the field to allow it, and withdrawing one is a cancel
	rather than a blank. All three are handled here so a comment either lands
	where the reports look or fails loudly.

	An empty comment means withdraw. The dialog opens on whatever is already
	filed, so choosing the blank option is a deliberate act and not an absence of
	input -- which is why it is not simply ignored here.

	Returns the record a comment now lives on, or None when there is none to
	point at: nothing was filed, or what was filed has just been withdrawn.
	"""
	frappe.only_for(("Academics User", "Education Manager", "System Manager"))

	supplementary = sbool(supplementary)
	doctype = "Supplementary Academic Remark" if supplementary else "Academic Remark"
	fieldname = "supp_remark" if supplementary else "remark"

	comment = (comment or "").strip()
	if comment and comment not in remark_codes(doctype):
		frappe.throw(_("{0} is not a comment code.").format(frappe.bold(comment)))

	keys = {
		"student": student,
		"course": course,
		"academic_year": academic_year,
		"academic_term": academic_term,
	}
	existing = frappe.get_all(
		doctype,
		fields=["name", "docstatus"],
		filters=dict(keys, docstatus=["<", 2]),
		# A submitted record is the one the reports read, so it is the one to
		# write to when a draft happens to exist alongside it.
		order_by="docstatus desc",
		limit=1,
	)

	if not existing:
		if not comment:
			return None
		# These doctypes require the comment, so there is no such thing as an
		# empty one to create.
		record = frappe.get_doc(dict(keys, doctype=doctype, **{fieldname: comment}))
		record.insert()
		record.submit()
		return record.name

	record = existing[0]

	if record.docstatus == 0:
		# A draft is invisible to every reader — they all filter on submitted —
		# so writing to one and reporting success would leave the comment
		# nowhere, while the sheet went on refusing approval for want of it.
		# Fill the draft in and file it properly instead.
		if not comment:
			# Nothing was ever filed, so there is nothing to clear.
			return None
		draft = frappe.get_doc(doctype, record.name)
		draft.set(fieldname, comment)
		draft.save()
		draft.submit()
		return draft.name

	if not comment:
		# Withdrawing a filed comment. It cannot be done by blanking the field:
		# the field is required, so a remark with no remark on it is not a
		# record of anything. It would also be invisible rather than absent --
		# every reader tests the field and skips the row, so the comment would
		# vanish from the reports while `validate_every_student_has_a_comment`
		# went on refusing to approve the sheet for want of one, with nothing
		# anywhere saying it had been cleared.
		#
		# Cancelled rather than deleted. A judgement that was filed and then
		# taken back is part of what QA did, and cancelling keeps it: readers
		# filter on submitted so it leaves the reports at once, and the lookup
		# above ignores it so the next comment files cleanly against a new
		# record.
		frappe.get_doc(doctype, record.name).cancel()
		return None

	# Written straight to the field: the record is submitted and the field is not
	# amendable, so there is no document save to make. That also means none of the
	# document events fire -- including the one hooks.py registers on this exact
	# doctype to take a provisional registration off a student once their result
	# settles. The other three paths above submit or cancel a document and get it
	# for free; this one has to ask.
	#
	# Without it a corrected comment waits for the nightly sweep, and one made
	# after the last date to register arrives too late to act on at all.
	frappe.db.set_value(doctype, record.name, fieldname, comment)

	from education_extension.education_extension.registration import (
		recheck_provisional_registrations,
	)

	recheck_provisional_registrations(student)
	return record.name


def get_course_results(course, academic_term):
	"""Every student's marks for one course in a term, grouped by student.

	The by-course counterpart of get_assessment_results, and it resolves the same
	way: an approved Course Mark Sheet is the record for the course it covers, and
	Assessment Result answers for everything else.
	"""
	results = frappe.get_all(
		"Assessment Result",
		fields=[
			"student",
			"assessment_group",
			"custom_sitting as sitting",
			"total_score",
			"maximum_score",
		],
		filters={"course": course, "academic_term": academic_term, "docstatus": 1},
		limit_page_length=0,
	)

	by_student = {}
	for result in results:
		row = dict(result)
		row["course"] = course
		by_student.setdefault(result.student, []).append(row)

	# Per sitting per student, for the same reason the by-student version does it:
	# a sheet answers for the sitting it covers and says nothing about the others.
	from_sheet = {}
	for row in _sheet_mark_rows(
		"sheet.course = %(course)s and sheet.academic_term = %(academic_term)s",
		{"course": course, "academic_term": academic_term},
	):
		score = _sheet_mark(row)
		if score is None:
			continue
		from_sheet.setdefault(row.student, []).append(
			{
				"course": course,
				"assessment_group": row.assessment_group,
				"sitting": row.sitting,
				"total_score": score,
				"maximum_score": row.maximum_score or 100,
				"special_dispensation": row.special_dispensation,
			}
		)
	return _merge_sheet_marks(by_student, from_sheet)


def course_marks(course, academic_year, academic_term):
	"""One row per student for a whole course, from wherever its marks live.

	What the Course Results report shows. A sheet still in review is not read
	here — it is not approved, so it is not yet the record — which is why the
	sheet builds its own QA view from its own entries through review_rows below.
	"""
	from education_extension.education_extension.doctype.course_mark_scheme.course_mark_scheme import (
		get_scheme,
	)

	scheme = get_scheme(course, academic_year)
	criteria = list(scheme.criteria) if scheme else []

	return {
		"criteria": criteria,
		"rows": review_rows(course, academic_term, criteria, get_course_results(course, academic_term)),
		"scheme": scheme.name if scheme else None,
	}


def review_rows(course, academic_term, criteria, by_student):
	"""A row per student in the shape a reviewer reads: the score for each
	assessment, the semester mark, the final mark, the supplementary mark and the
	stored comments.

	Shared so the report and the sheet's own QA view cannot drift into showing
	the same course two different ways.
	"""
	from education_extension.education_extension.doctype.marking_settings.marking_settings import (
		order_students,
	)

	comments = _course_remarks(course, academic_term, "Academic Remark", "remark")
	supp_comments = _course_remarks(
		course, academic_term, "Supplementary Academic Remark", "supp_remark"
	)
	names = _student_names(by_student)

	rows = []
	for student in order_students(list(by_student)):
		results = by_student[student]
		resolved = resolve_results(results)
		by_name = {group.casefold(): group for group in resolved}

		scores = {}
		for row in criteria:
			group = row.assessment_group
			matched = by_name.get(group.casefold())
			ratio = score_ratio(resolved[matched]) if matched else None
			scores[group] = round_half_up(ratio * 100) if ratio is not None else "-"

		computed = (
			calculate_course_mark(criteria, results)
			if criteria
			else legacy_course_marks(results).get(course)
		)
		complete = computed and computed["dp_complete"] and computed["exams_complete"]

		rows.append(
			{
				"student": student,
				"student_name": names.get(student, student),
				"scores": scores,
				"dp": round_half_up(computed["dp"]) if computed and computed["dp_complete"] else NO_MARK,
				"final_mark": round_half_up(computed["final_mark"]) if complete else NO_MARK,
				# What the cap took the final mark down from, for the staff who
				# check it; empty where nothing was capped.
				"uncapped_final_mark": (
					round_half_up(computed["uncapped_final_mark"])
					if complete and computed["final_mark"] != computed["uncapped_final_mark"]
					else ""
				),
				"supplementary": _supplementary_for(results),
				"remark": comments.get(student, ""),
				"supp_remark": supp_comments.get(student, ""),
				"missing": (computed or {}).get("missing") or [],
				"failed_subminima": (computed or {}).get("failed_subminima") or [],
			}
		)

	return rows


def _supplementary_for(results):
	"""The supplementary mark among a student's results, as a percentage."""
	for result in results:
		_group, sitting = sitting_of(result)
		if sitting != SUPPLEMENTARY:
			continue
		ratio = score_ratio(result)
		if ratio is not None:
			return round_half_up(ratio * 100)
	return NO_MARK


def _course_remarks(course, academic_term, doctype, fieldname):
	rows = frappe.get_all(
		doctype,
		fields=["student", fieldname],
		filters={"course": course, "academic_term": academic_term, "docstatus": 1},
		limit_page_length=0,
	)
	return {row.student: row.get(fieldname) for row in rows if row.get(fieldname)}


def _student_names(by_student):
	"""What to call each student, in the form Marking Settings asks for.

	Surname first was hard-coded here, and the mark entry grid beside the QA
	review showed the name as recorded, so the same class was named two ways on
	one form. `display_names` is now the one home for it, and the middle name
	travels with the first.
	"""
	from education_extension.education_extension.doctype.marking_settings.marking_settings import (
		display_names,
	)

	return display_names(list(by_student))


def final_marks(student, academic_year, academic_term):
	"""Final mark per course in the form the printed report shows it: a whole
	percentage, or a dash while the marks are incomplete."""
	return {
		course: format_mark(marks["final_mark"], marks["dp_complete"] and marks["exams_complete"])
		for course, marks in student_marks(student, academic_year, academic_term).items()
	}


@frappe.whitelist()
def get_student_grades(academic_year, academic_term):
	"""The grades table for the logged-in student, ready to render.

	The portal used to fetch raw results and work the marks out in the browser,
	which meant the weightings existed a second time in JavaScript. It now asks
	for the finished rows, so there is one calculation and a student cannot see a
	mark the server did not produce.

	The student is taken from the session, never from the caller.
	"""
	from education_extension.education_extension.api import _current_user_student
	from education_extension.education_extension.doctype.progress_report_issue_date.progress_report_issue_date import (
		is_released,
	)

	student = _current_user_student()
	if not student:
		return _nothing_to_show(False, _("Your student details could not be loaded."))

	# Approved is not the same as published. Marks wait here until the term's
	# release moment, however far through checking and approval they are.
	#
	# The semester mark can be let out ahead of the rest, so a student knows what
	# they are carrying into the exam room. That is a release of its own: it
	# shows the DP column and nothing else, and says so.
	results_out = is_released(academic_year, academic_term, ISSUE_DATE_STANDARD)
	semester_mark_out = is_released(academic_year, academic_term, ISSUE_DATE_SEMESTER_MARK)
	if not (results_out or semester_mark_out):
		return _nothing_to_show(
			False, _("Results for {0} have not been published yet.").format(academic_term)
		)

	# Read once and used twice: the marks are worked out from these, and so is the
	# supplementary column.
	by_course = get_assessment_results(student, academic_term)
	marks = student_marks(student, academic_year, academic_term, by_course)
	comments = _remarks(student, academic_term, "Academic Remark", "remark")

	# The supplementary sitting is released on its own date, so a student can be
	# looking at their main marks while the supplementary ones are still held. A
	# supplementary is a re-sit of an exam, so it cannot be out while the exams
	# themselves are not.
	if results_out and is_released(academic_year, academic_term, ISSUE_DATE_SUPPLEMENTARY):
		supplementary = _supplementary_marks(by_course)
		supplementary_comments = _remarks(
			student, academic_term, "Supplementary Academic Remark", "supp_remark"
		)
	else:
		supplementary, supplementary_comments = {}, {}

	rows = []
	for course in sorted(marks):
		computed = marks[course]
		complete = computed["dp_complete"] and computed["exams_complete"]
		rows.append(
			{
				# The table keys rows by id; a course appears once per term.
				"id": course,
				"course": course,
				"dp": f"{round_half_up(computed['dp'])}%" if computed["dp_complete"] else NO_MARK,
				# Left out rather than hidden where only the semester mark is out.
				# This payload reaches the browser, so a final mark sent with a
				# flag saying not to draw it is a published final mark.
				"final_mark": (
					f"{round_half_up(computed['final_mark'])}%"
					if results_out and complete
					else NO_MARK
				),
				"remark": comments.get(course, NO_MARK) if results_out else NO_MARK,
				"supp_exam": supplementary.get(course, NO_MARK),
				"supp_remark": supplementary_comments.get(course, NO_MARK),
			}
		)

	return {
		"rows": rows,
		# The supplementary columns only appear when the student has something in
		# them, which most do not.
		"has_supplementary": bool(supplementary or supplementary_comments),
		# False while only the semester mark is out, so the page can drop the
		# columns it has no values for and say why they are not there yet.
		"has_final_marks": results_out,
		# A module with nothing recorded is only worth saying once the results
		# are out. Mid-term it is marking in progress, which is not news.
		"without_results": (
			_notices_for_missing_results(student, academic_year, academic_term, by_course)
			if results_out
			else []
		),
		"released": True,
		"message": None,
	}



@frappe.whitelist()
def get_student_terms():
	"""The terms the logged-in student can pick on the Grades page, oldest
	first, and the one the page should open on.

	Opens on the newest term with anything released -- the results, or the
	semester mark ahead of them, which is the newest thing a student has to see
	while the exams are being marked -- rather than on the newest enrolment,
	which registration creates for next year weeks before it has any results.

	The student is taken from the session, never from the caller.
	"""
	from education_extension.education_extension.api import _current_user_student
	from education_extension.education_extension.doctype.progress_report_issue_date.progress_report_issue_date import (
		enrolled_terms,
		latest_released_term,
	)

	student = _current_user_student()
	if not student:
		return {"terms": [], "default": None}

	return {
		"terms": list(reversed(enrolled_terms(student))),
		"default": latest_released_term(student, (ISSUE_DATE_STANDARD, ISSUE_DATE_SEMESTER_MARK)),
	}

def _notices_for_missing_results(student, academic_year, academic_term, by_course):
	"""What the academic office has said about this student's unmarked modules.

	The table is built from the marks, so a module with none has no row in it:
	a student looking for a result they were expecting finds nothing, and
	nothing saying why. The portal used to paper over that with a line of text
	naming one module, hard-coded into the page, shown to every student on every
	term and true only until somebody remembered to take it out.

	A module is named here only where there is a Course Results Notice for it.
	The absence on its own is not news a student can act on -- still being
	marked, never sat, dropped after registering are the same absence in the
	data, and the page cannot tell which -- so saying "no results, ask the
	office" told a student nothing they did not already know and invited a call
	the office could not answer either. Where the office has recorded the reason
	there is something worth reading, and that is the only case this returns.

	Only reached once the term has been released, so a module still being marked
	part-way through a term says nothing by default.
	"""
	from education_extension.education_extension.doctype.course_results_notice.course_results_notice import (
		notices_for,
	)
	from education_extension.education_extension.registration import registered_courses

	registered = registered_courses(student, academic_year, academic_term)
	courses = sorted(course for course in registered if course not in by_course)
	notices = notices_for(academic_term, courses)

	return [
		{"course": course, "reason": notices[course]}
		for course in courses
		if course in notices
	]


def _nothing_to_show(released, message):
	"""An empty table with the reason attached, so the portal can say why rather
	than implying the student has no marks."""
	return {
		"rows": [],
		"has_supplementary": False,
		"has_final_marks": False,
		"without_results": [],
		"released": released,
		"message": message,
	}


def _supplementary_marks(by_course):
	"""The supplementary exam mark per course, as a percentage. Reported on its
	own and never folded into the final mark.

	Read from the resolved marks through the same helper the staff side uses.
	Querying Assessment Result directly, as this once did, could not see a
	supplementary captured on an approved Course Mark Sheet — so a student was
	shown a dash for a re-sit the Course Results report showed a mark for.
	"""
	marks = {}
	for course, results in by_course.items():
		mark = _supplementary_for(results)
		if mark != NO_MARK:
			marks[course] = f"{mark}%"

	return marks


def _remarks(student, academic_term, doctype, fieldname):
	"""Stored comments per course. Never derived from the mark — a course with
	no comment on file shows nothing."""
	rows = frappe.get_all(
		doctype,
		fields=["course", fieldname],
		filters={"student": student, "academic_term": academic_term, "docstatus": 1},
		limit_page_length=0,
	)
	return {row.course: row.get(fieldname) for row in rows if row.get(fieldname)}


def format_mark(mark, complete):
	"""The report's convention: a whole percentage, or a dash when incomplete."""
	return round_half_up(mark) if complete else NO_MARK


# ---------------------------------------------------------------------------
# Proving the new calculation against the old one
# ---------------------------------------------------------------------------


@frappe.whitelist()
def compare_with_legacy(academic_year, academic_term, students=None):
	"""Run both calculations over a whole term and report every disagreement.

	Read-only. This is the gate for step 3: until it comes back with no
	disagreements for a real term, nothing should be pointed at the scheme.

	    bench --site <site> execute \\
	        education_extension.education_extension.marking.compare_with_legacy \\
	        --kwargs "{'academic_year': '2026-2027', 'academic_term': '2026-2027 (Semester 1)'}"
	"""
	frappe.only_for(("Academics User", "Education Manager", "System Manager"))

	if isinstance(students, str):
		students = frappe.parse_json(students)
	if not students:
		students = frappe.get_all(
			"Assessment Result",
			filters={"academic_term": academic_term, "docstatus": 1},
			distinct=True,
			pluck="student",
			limit_page_length=0,
		)

	report = {
		"academic_year": academic_year,
		"academic_term": academic_term,
		"students": len(students),
		"compared": 0,
		"agreed": 0,
		"disagreements": [],
		"courses_without_a_scheme": set(),
		"notes": [],
	}

	non_percentage_courses = set()

	for student in students:
		doc = frappe._dict(
			{"student": student, "academic_year": academic_year, "academic_term": academic_term}
		)
		legacy_marks = calculate_final_results(get_results(doc))
		scheme_marks = get_course_marks(student, academic_year, academic_term)

		for course, legacy in legacy_marks.items():
			computed = scheme_marks.get(course)
			if not computed:
				report["courses_without_a_scheme"].add(course)
				continue

			scheme_mark = format_mark(
				computed["final_mark"], computed["dp_complete"] and computed["exams_complete"]
			)
			report["compared"] += 1

			if scheme_mark == legacy:
				report["agreed"] += 1
			else:
				report["disagreements"].append(
					{
						"student": student,
						"course": course,
						"legacy": legacy,
						"scheme": scheme_mark,
						"missing": computed["missing"],
						"unscheduled": computed["unscheduled"],
					}
				)

	# The legacy calculation reads a score as a percentage outright; this one
	# divides by the assessment's maximum. They only agree where that maximum is
	# 100, so anywhere it is not is worth seeing before reading the disagreements.
	for row in frappe.get_all(
		"Assessment Result",
		fields=["course", "maximum_score"],
		filters={"academic_term": academic_term, "docstatus": 1},
		limit_page_length=0,
	):
		if row.maximum_score and float(row.maximum_score) != 100:
			non_percentage_courses.add(row.course)

	if non_percentage_courses:
		report["notes"].append(
			"These courses have results marked out of something other than 100, which the "
			"legacy calculation ignores: " + ", ".join(sorted(non_percentage_courses))
		)

	report["courses_without_a_scheme"] = sorted(report["courses_without_a_scheme"])
	if report["courses_without_a_scheme"]:
		report["notes"].append(
			"{0} course(s) have no submitted scheme for {1} and were not compared. Run "
			"generate_legacy_schemes for that year first.".format(
				len(report["courses_without_a_scheme"]), academic_year
			)
		)

	report["clean"] = report["compared"] > 0 and not report["disagreements"]
	return report
