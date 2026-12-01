<template>
	<div>
		<!-- Named by the server, for this student and this term, and gone of its
		     own accord once the marks land. What stood here was a line of text
		     naming one module, shown to everybody on every term.

		     Only modules the academic office has recorded a reason for, on a
		     Course Results Notice. A module with no marks and no reason is not
		     mentioned: the page cannot tell marking in progress from a paper
		     never sat from a module dropped after registering, and saying so
		     told the student nothing and sent them to an office that had not
		     written anything down either. -->
		<div
			v-if="withoutResults.length"
			class="flex items-start gap-2 border-b border-amber-200 bg-amber-50 px-5 py-3 text-sm text-amber-800"
		>
			<FeatherIcon name="info" class="mt-0.5 h-4 w-4 shrink-0" />
			<div>
				<div class="font-medium">No results have been recorded for:</div>
				<div v-for="row in withoutResults" :key="row.course" class="mt-0.5">
					{{ row.course }} — {{ row.reason }}
				</div>
			</div>
		</div>
		<!-- Said once, above the table, rather than as a dash in every row. The
		     semester mark goes out before the exams are marked so a student knows
		     what they are carrying into the exam room; the rest follows later. -->
		<div
			v-if="view.state === 'table' && !hasFinalMarks"
			class="flex items-start gap-2 border-b border-blue-200 bg-blue-50 px-5 py-3 text-sm text-blue-800"
		>
			<FeatherIcon name="info" class="mt-0.5 h-4 w-4 shrink-0" />
			<div>
				These are your semester marks. Exam results for this term have not been
				published yet.
			</div>
		</div>
		<div class="px-5 py-4">
			<Dropdown class="mb-4" :options="allTerms">
				<template #default="{ open }">
					<Button :label="selectedTerm || 'Select a term'">
						<template #suffix>
							<FeatherIcon
								:name="open ? 'chevron-up' : 'chevron-down'"
								class="h-4 text-gray-600"
							/>
						</template>
					</Button>
				</template>
			</Dropdown>
			<div v-if="view.state === 'table'" class="grades-table">
				<ListView
					:columns="tableColumns"
					:rows="tableRows"
					:options="{
						selectable: false,
						showTooltip: false,
						onRowClick: () => {},
					}"
					row-key="id"
				/>
			</div>
			<ErrorMessage v-else-if="view.state === 'error'" class="py-6" :message="loadError" />
			<MissingData v-else :message="view.message" />
		</div>
	</div>
</template>
<script>
// The term the student last chose, kept for as long as the portal stays open.
// Module scope rather than component state: the page is unmounted whenever the
// student goes to another page, and coming back used to drop them on a
// different term from the one they had been reading.
const remembered = { term: '' }
</script>

<script setup>
import {
	Dropdown,
	ErrorMessage,
	FeatherIcon,
	ListView,
	createListResource,
	frappeRequest,
} from 'frappe-ui'
import { computed, reactive, ref, watch } from 'vue'
import { studentStore } from '@/stores/student'
import MissingData from '@/components/MissingData.vue'

const { getStudentInfo } = studentStore()

// Held as a ref, not unwrapped here: the store fills it in from its own
// request and replaces the object when it lands, so reading `.value` once at
// setup would pin whatever happened to be there at the time.
const studentInfo = getStudentInfo()
const student = computed(() => studentInfo.value?.name)

const allTerms = ref([])
const selectedTerm = ref('')

// The finished table, worked out on the server. The marks used to be calculated
// here, which meant the weightings and the course rules existed a second time in
// JavaScript and could drift from the ones the printed report uses.
//
// Fetched by hand rather than through createResource, which keeps whichever
// response lands last. Opening the page asked for one term and a student who
// picked another before it answered got the slow answer drawn under the term
// they had picked -- the second semester's name over the first semester's
// modules, which read as modules vanishing and coming back.
const grades = reactive({ data: null, loading: false, fetched: false, error: null })
let latestRequest = 0

// The terms on offer are the ones the student is actually enrolled for, not
// every Academic Term on the site. A student can hold more than one enrolment
// in a term, and the term is optional on an enrolment, so the responses are
// reduced to the distinct terms that carry one.
const enrollments = createListResource({
	doctype: 'Program Enrollment',
	fields: ['academic_year', 'academic_term'],
	pageLength: 256,
	auto: false,
	onSuccess: (response) => {
		const byTerm = new Map()
		for (const enrollment of response) {
			// `academic_term` is a link to Academic Term, so its value is that
			// doctype's docname — `${academic_year} (${term_name})`, the same string
			// the filters need.
			if (enrollment.academic_term && !byTerm.has(enrollment.academic_term)) {
				byTerm.set(enrollment.academic_term, enrollment.academic_year)
			}
		}

		// The docname sorts by year and then term, so this is chronological.
		const terms = [...byTerm.keys()].sort()
		allTerms.value = terms.map((term) => ({
			label: term,
			onClick: () => {
				if (selectedTerm.value === term) return
				loadTerm(byTerm.get(term), term)
			},
		}))

		// The latest term, unless the student has already chosen one. It used to
		// be the store's current programme, which the education app works out as
		// the *oldest* enrolment in a year that has not ended -- so from the
		// second semester on, the page opened on the first semester every time
		// and a student had to find their current marks in the dropdown again.
		const term = terms.includes(remembered.term) ? remembered.term : terms[terms.length - 1]
		if (term) loadTerm(byTerm.get(term), term)
	},
})

// Fetched as soon as there is a student to fetch them for, whether the store
// had already loaded by the time this page mounted or lands later.
watch(
	student,
	(name) => {
		if (!name) return
		enrollments.update({ filters: { student: name, docstatus: 1 } })
		enrollments.reload()
	},
	{ immediate: true },
)

// Selects a term and refetches the table for it, so what is on screen always
// matches the selection: an answer for a term the student has since moved away
// from is dropped when it lands.
const loadTerm = async (academic_year, academic_term) => {
	selectedTerm.value = academic_term
	remembered.term = academic_term
	if (!student.value) return

	const request = ++latestRequest
	grades.loading = true
	grades.error = null
	try {
		const data = await frappeRequest({
			url: 'education_extension.education_extension.marking.get_student_grades',
			params: { academic_year: academic_year, academic_term: academic_term },
		})
		if (request !== latestRequest) return
		grades.data = data
	} catch (error) {
		if (request !== latestRequest) return
		grades.data = null
		grades.error = error
	} finally {
		if (request === latestRequest) {
			grades.loading = false
			grades.fetched = true
		}
	}
}

const tableRows = computed(() => grades.data?.rows || [])

// Whether the exam results are out, or only the semester mark. The server
// decides and sends nothing it has not released.
const hasFinalMarks = computed(() => Boolean(grades.data?.has_final_marks))

// Modules this student is registered for that have no marks and that the
// academic office has written a notice about. Shown only alongside a table,
// because that is the state the server works it out for: before a term is
// released there is no table and nothing is late.
const withoutResults = computed(() =>
	view.value.state === 'table' ? grades.data?.without_results || [] : [],
)

const tableColumns = computed(() => {
	const columns = [
		{ label: 'Course', key: 'course' },
		{ label: 'DP', key: 'dp' },
	]

	// Dropped, not blanked, while only the semester mark is out: the server
	// sends no final marks or remarks then, so a column of dashes would read as
	// "you scored nothing" rather than "these are not out yet".
	if (grades.data?.has_final_marks) {
		columns.push(
			{ label: 'Final Mark', key: 'final_mark' },
			{ label: 'Remark', key: 'remark' },
		)
	}

	// The supplementary columns only appear when the student has something in
	// them; the server decides, because it is what looked.
	if (grades.data?.has_supplementary) {
		columns.push(
			{ label: 'Supp Exam', key: 'supp_exam' },
			{ label: 'Supp Remark', key: 'supp_remark' },
		)
	}
	return columns
})

// The first failure across the two requests, if any. Shown in place of the
// table rather than leaving an empty one behind.
const loadError = computed(() => enrollments.list.error || grades.error)

// What the page shows: the table, an error, or a message standing in for it.
// Ordered so the more specific reason wins — an unloaded student reads better
// than "no grades found", which is what an empty table would have implied.
const view = computed(() => {
	const message = (text) => ({ state: 'message', message: text })

	if (loadError.value) return { state: 'error' }
	if (!student.value) return message('Your student details could not be loaded.')
	if (enrollments.list.loading || !enrollments.list.fetched) return message('Loading grades...')
	if (!allTerms.value.length) return message('You are not enrolled for any term yet.')
	if (!selectedTerm.value) return message('Select a term to see your grades.')
	if (grades.loading || !grades.fetched) return message('Loading grades...')
	// The server says why there is nothing rather than leaving the page to guess:
	// results held back before their release date read very differently from
	// results that do not exist.
	if (grades.data?.message) return message(grades.data.message)
	if (!tableRows.value.length) return message(`No grades found for ${selectedTerm.value}.`)
	return { state: 'table' }
})
</script>

<style scoped>
.grades-table :deep(.overflow-x-auto) {
	overflow-x: visible;
}
</style>
