# Copyright (c) 2026, Asante Solutions and contributors
# For license information, please see license.txt

"""The LMS mirror of a Program Enrollment through cancel and amend.

Run locally with:
    from education_extension.education_extension.test_lms_sync import run_tests
    run_tests()
"""

import unittest
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from education_extension.education_extension import lms_sync
from education_extension.education_extension.testing import needs_doctype


def run_inline(method, **kwargs):
	"""The queued job, run on the spot so its effect can be read back. The
	jobs are queued after commit in real use, and these tests roll back."""
	getattr(lms_sync, method)(**kwargs)


class TestCancellingAProgramEnrollment(IntegrationTestCase):
	"""Cancelling used to leave the student in the LMS programme, so they went
	on seeing its courses; only deleting took them out. And withdrawing a course
	ignored that another enrolment might still include it."""

	def setUp(self):
		needs_doctype(self, "Program Enrollment", "LMS Enrollment", "LMS Program")
		if not (lms_sync.lms_installed() and lms_sync.service_user_ready()):
			self.skipTest("this site has no LMS to mirror into")
		self.enqueue = patch.object(lms_sync, "enqueue", run_inline)
		self.enqueue.start()
		self.pe = self.an_enrollment_the_lms_mirrors()
		self.member = lms_sync.student_login(self.pe.student)
		# Mirrored as it should already be, so each test starts from a known state.
		lms_sync.add_program_member(self.pe.program, self.pe.student)
		for course in self.courses(self.pe):
			lms_sync.add_course_enrollment(course, self.pe.student)
		self.assertEqual(set(self.lms_courses()), set(self.slugs(self.pe)), "not mirrored to begin with")

	def tearDown(self):
		self.enqueue.stop()
		frappe.db.rollback()
		frappe.set_user("Administrator")

	@staticmethod
	def an_enrollment_the_lms_mirrors():
		"""A submitted enrolment whose programme and courses all exist in the LMS,
		for a student who can sign in to it."""
		for name in frappe.get_all(
			"Program Enrollment", filters={"docstatus": 1}, pluck="name", order_by="creation desc"
		):
			pe = frappe.get_doc("Program Enrollment", name)
			courses = TestCancellingAProgramEnrollment.courses(pe)
			if (
				len(courses) > 1
				and lms_sync.student_login(pe.student)
				and frappe.db.exists("LMS Program", pe.program)
				and all(frappe.db.exists("LMS Course", lms_sync.course_slug(c)) for c in courses)
			):
				return pe
		raise unittest.SkipTest("no submitted enrolment here is fully mirrored in the LMS")

	@staticmethod
	def courses(pe):
		return frappe.get_all("Course Enrollment", filters={"program_enrollment": pe.name}, pluck="course")

	def slugs(self, pe):
		return [lms_sync.course_slug(c) for c in self.courses(pe)]

	def lms_courses(self, slugs=None):
		return frappe.get_all(
			"LMS Enrollment",
			filters={"member": self.member, "course": ["in", slugs or self.slugs(self.pe)]},
			pluck="course",
		)

	def in_lms_program(self):
		return bool(
			frappe.db.exists("LMS Program Member", {"parent": self.pe.program, "member": self.member})
		)

	def a_second_enrollment(self, courses):
		"""Another submitted enrolment for the same student and programme, in a
		different term, carrying `courses` -- a module repeated later on."""
		term = frappe.db.get_value(
			"Academic Term",
			{"name": ["!=", self.pe.academic_term], "academic_year": self.pe.academic_year},
		) or frappe.db.get_value("Academic Term", {"name": ["!=", self.pe.academic_term]})
		if not term:
			self.skipTest("this site has only one academic term")

		second = frappe.copy_doc(self.pe)
		second.academic_term = term
		second.academic_year = frappe.db.get_value("Academic Term", term, "academic_year")
		second.courses = [row for row in second.courses if row.course in courses]
		second.insert()
		second.submit()
		self.assertEqual(set(self.courses(second)), set(courses))
		return second

	def test_cancelling_withdraws_the_lms_courses_and_the_programme(self):
		slugs = self.slugs(self.pe)
		self.pe.cancel()

		self.assertEqual(self.lms_courses(slugs), [])
		self.assertFalse(self.in_lms_program(), "still a member of the LMS programme")

	def test_amending_a_cancelled_enrollment_brings_them_back(self):
		slugs = self.slugs(self.pe)
		self.pe.cancel()

		amended = frappe.copy_doc(self.pe)
		amended.amended_from = self.pe.name
		amended.insert()
		amended.submit()

		self.assertEqual(set(self.lms_courses(slugs)), set(slugs))
		self.assertTrue(self.in_lms_program())

	def test_a_draft_does_not_let_a_student_into_the_lms_programme(self):
		"""Membership follows submission. A draft amendment, not yet submitted,
		is not a registration."""
		self.pe.cancel()

		draft = frappe.copy_doc(self.pe)
		draft.amended_from = self.pe.name
		draft.insert()

		self.assertFalse(self.in_lms_program())

	def test_a_course_in_another_active_enrollment_is_kept(self):
		courses = self.courses(self.pe)
		shared, others = courses[0], courses[1:]
		self.a_second_enrollment([shared])

		self.pe.cancel()

		self.assertEqual(self.lms_courses([lms_sync.course_slug(shared)]), [lms_sync.course_slug(shared)])
		self.assertEqual(self.lms_courses([lms_sync.course_slug(c) for c in others]), [])

	def test_the_programme_is_kept_while_another_enrollment_is_in_it(self):
		self.a_second_enrollment(self.courses(self.pe)[:1])

		self.pe.cancel()

		self.assertTrue(self.in_lms_program())

	def test_deleting_keeps_a_shared_course_too(self):
		"""The same rule on the older path: deleting went through the same
		withdrawal and had the same blind spot."""
		shared = self.courses(self.pe)[0]
		self.a_second_enrollment([shared])

		self.pe.cancel()
		frappe.delete_doc("Program Enrollment", self.pe.name)

		self.assertEqual(self.lms_courses([lms_sync.course_slug(shared)]), [lms_sync.course_slug(shared)])
		self.assertTrue(self.in_lms_program())


def run_tests(verbosity=2):
	"""Run these from a console, since bench run-tests cannot bootstrap this site."""
	suite = unittest.TestSuite()
	loader = unittest.TestLoader()
	for case in (TestCancellingAProgramEnrollment,):
		suite.addTests(loader.loadTestsFromTestCase(case))
	return unittest.TextTestRunner(verbosity=verbosity).run(suite)
