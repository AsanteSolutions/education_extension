// Copyright (c) 2026, Asante Solutions and contributors
// For license information, please see license.txt

const ENTRY_STATES = ['Awaiting Entry', 'In Entry']
const MODERATION_STATES = ['Checked', 'Moderated']

// A method of the sheet, run against the stored sheet rather than against the
// browser's copy of it.
//
// `frm.call` posts the whole client-side document, and the server refuses it
// unless its timestamp still matches the database. Saving marks bumps that
// timestamp, and the `reload_doc` that follows takes the document out of
// `locals` while it fetches the new one, so the debounced totals call kept
// landing in that window and failing two ways: "has been modified after you
// have opened it" against the sheet the save had just bumped, or, once the
// document was gone from `locals`, nothing to send at all -- jQuery drops the
// undefined key and the server is asked to run the method on no document.
//
// None of these methods reads anything off the form. The cells typed but not
// saved travel in `changes`, so the name is all the server needs, and the marks
// go onto the sheet as it stands rather than onto a copy the browser took some
// time ago. Two lecturers entering different columns now both land.
function sheet_call(frm, method, args) {
	return frappe.xcall('run_doc_method', {
		dt: frm.doctype,
		dn: frm.docname,
		method: method,
		args: args || {},
	})
}

frappe.ui.form.on('Course Mark Sheet', {
	// The tick is hidden off a main sheet, and the server refuses it there, so a
	// sitting changed after ticking it would otherwise fail to save over a box
	// nobody can see.
	sitting: function (frm) {
		if (frm.doc.sitting !== 'Main' && frm.doc.special_dispensation) {
			frm.set_value('special_dispensation', 0)
		}
	},

	refresh: function (frm) {
		// Every final mark on the sheet is capped, and none of the marks show it,
		// so it is said at the top rather than left to be noticed in the totals.
		frm.set_intro(
			frm.doc.special_dispensation
				? __('Special dispensation: final marks on this sheet are capped.')
				: '',
			'orange',
		)
		// The cap is the original's, like the scheme; the server refuses a
		// different one, so the box is not offered.
		frm.set_df_property('special_dispensation', 'read_only', frm.doc.addendum_to ? 1 : 0)
		if (frm.doc.addendum_to) {
			frm.dashboard.set_headline_alert(
				__(
					'Addendum to {0}: only the students missing from it, marked against its scheme.',
					[frappe.utils.get_form_link('Course Mark Sheet', frm.doc.addendum_to, true)],
				),
				'blue',
			)
		}
		if (frm.is_new()) return

		// A student left off a sheet that has since been approved. The approved
		// sheet cannot take them without being cancelled, which would take
		// everyone else's result down with it.
		if (
			frm.doc.docstatus === 1 &&
			!frm.doc.addendum_to &&
			frappe.user.has_role(['Academics User', 'Education Manager', 'System Manager'])
		) {
			frm.add_custom_button(__('Add Missed Students'), () => open_addendum(frm))
		}

		if (ENTRY_STATES.includes(frm.doc.workflow_state)) {
			frm.add_custom_button(__('Generate Entries'), () => generate_entries(frm))
			offer_scheme_update(frm)
		}

		if (MODERATION_STATES.includes(frm.doc.workflow_state)) {
			frm.add_custom_button(__('Moderate Marks'), () => moderate(frm), __('Moderation'))
			if (frm.doc.moderation_method && frm.doc.moderation_method !== 'None') {
				frm.add_custom_button(
					__('Clear Moderation'),
					() => clear_moderation(frm),
					__('Moderation'),
				)
			}
		}

		if (frm.doc.docstatus === 0 && !ENTRY_STATES.includes(frm.doc.workflow_state)) {
			frm.add_custom_button(__('Return for Correction'), () => return_for_correction(frm))
		}

		// The coursework is marked weeks before the exams are, so the semester
		// mark is signed off on its own and students can see what they carry
		// into the exam room. Offered until the sheet itself is approved, after
		// which the whole sheet speaks for the marks.
		if (frm.doc.docstatus === 0) {
			if (frm.doc.semester_mark_approved) {
				frm.add_custom_button(
					__('Withdraw Semester Mark'),
					() => withdraw_semester_mark(frm),
					__('Semester Mark'),
				)
			} else {
				frm.add_custom_button(
					__('Approve Semester Mark'),
					() => approve_semester_mark(frm),
					__('Semester Mark'),
				)
			}
		}

		show_progress(frm)
		render_mark_entry(frm)
		render_qa_review(frm)
	},
})

// How much of the sheet is still outstanding, which is most of what the
// checking step consists of asking.
function show_progress(frm) {
	const entries = frm.doc.entries || []
	if (!entries.length) return

	const done = entries.filter((entry) => entry.status !== "Not Marked").length
	frm.dashboard.add_indicator(
		__('{0} of {1} marks entered', [done, entries.length]),
		done === entries.length ? 'green' : 'orange',
	)
}

function open_addendum(frm) {
	frappe.confirm(
		__(
			'Open an addendum for the students missing from this sheet? It goes through entry, checking and approval like this one did, and this sheet stays as it is.',
		),
		() => {
			frappe
				.xcall(
					'education_extension.education_extension.doctype.course_mark_sheet.course_mark_sheet.open_addendum',
					{ name: frm.doc.name },
				)
				.then((done) => {
					if (!done) return
					frappe.show_alert({
						message: done.opened
							? __('{0} opened for {1} students', [done.name, done.students])
							: __('{0} is already open for them', [done.name]),
						indicator: 'green',
					})
					frappe.set_route('Form', 'Course Mark Sheet', done.name)
				})
		},
	)
}

function generate_entries(frm) {
	sheet_call(frm, 'generate_entries').then((done) => {
		if (!done) return
		frappe.show_alert({
			message: __('{0} students, {1} marks to enter', [done.students, done.entries]),
			indicator: 'green',
		})
		frm.reload_doc()
	})
}

// A mark scheme is submittable, so correcting one leaves a new scheme and this
// sheet stamped with the old, cancelled one. Nothing could move it, so a sheet
// went on being marked against a scheme that had been withdrawn. Offered only
// when the two have actually parted company, and only with what it costs said
// in advance -- an assessment the scheme has dropped takes its marks with it.
function offer_scheme_update(frm) {
	sheet_call(frm, 'scheme_change').then((change) => {
		if (!change) return

		frm.dashboard.add_indicator(__('Mark scheme has been corrected'), 'orange')
		frm.add_custom_button(__('Update Mark Scheme'), () => {
			const lines = [
				__('Move this sheet from {0} to {1}?', [change.stamped, change.current]),
			]
			if (change.added.length) {
				lines.push(__('Added, and unmarked: {0}.', [change.added.join(', ')]))
			}
			if (change.removed.length) {
				lines.push(__('No longer on the scheme: {0}.', [change.removed.join(', ')]))
			}
			if (change.marks_lost.length) {
				lines.push(
					'<b>' +
						__('Marks already entered for {0} will be lost.', [
							change.marks_lost.join(', '),
						]) +
						'</b>',
				)
			}
			lines.push(__('Every other mark is kept.'))

			frappe.confirm(lines.join('<br>'), () => {
				sheet_call(frm, 'restamp_scheme').then((done) => {
					frappe.show_alert({
						message: __('Now marking against {0}', [done.current]),
						indicator: 'green',
					})
					if (done.moderation_withdrawn || done.semester_mark_withdrawn) {
						frappe.msgprint({
							title: __('Worked out under the old scheme'),
							message: __(
								'The weightings have changed, so anything resting on the old ones came off with them. Moderate and sign off again once the marks are right.',
							),
							indicator: 'orange',
						})
					}
					frm.reload_doc()
				})
			})
		})
	})
}

// Signing off the coursework half. The server refuses while any of it is
// unmarked and says which assessments are outstanding, so the check lives where
// the components do rather than being guessed at from the entries here.
function approve_semester_mark(frm) {
	frappe.confirm(
		__(
			'Sign off the semester mark? Students will see it once the Semester Mark release date for this term has passed. The exam marks are not included and still need the sheet approved.',
		),
		() => {
			sheet_call(frm, 'approve_semester_mark').then(() => {
				frappe.show_alert({ message: __('Semester mark signed off'), indicator: 'green' })
				frm.reload_doc()
			})
		},
	)
}

function withdraw_semester_mark(frm) {
	frappe.confirm(__('Take the semester mark back from students?'), () => {
		sheet_call(frm, 'withdraw_semester_mark').then(() => {
			frappe.show_alert({ message: __('Semester mark withdrawn'), indicator: 'orange' })
			frm.reload_doc()
		})
	})
}

// An addendum is moderated exactly as its original was, so the dialog opens on
// those figures, fixed. The server refuses anything else either way.
function moderate(frm) {
	if (!frm.doc.addendum_to) return moderation_dialog(frm)
	frappe.db
		.get_value('Course Mark Sheet', frm.doc.addendum_to, [
			'moderation_method',
			'moderation_value',
		])
		.then(({ message }) => {
			if (!message || !['Linear Scale', 'Flat Adjustment'].includes(message.moderation_method)) {
				frappe.msgprint(
					__('{0} was approved without moderation, so this addendum is not moderated either.', [
						frm.doc.addendum_to,
					]),
				)
				return
			}
			moderation_dialog(frm, {
				moderation_method: message.moderation_method,
				value: message.moderation_value,
				reason: __('As moderated on {0}.', [frm.doc.addendum_to]),
			})
		})
}

function moderation_dialog(frm, fixed) {
	const dialog = new frappe.ui.Dialog({
		title: __('Moderate Marks'),
		fields: [
			{
				// Named to match the server parameter, which cannot be called
				// `method` -- that collides with run_method's own argument and
				// the call fails before it reaches the controller.
				fieldname: 'moderation_method',
				fieldtype: 'Select',
				label: __('Method'),
				options: ['Linear Scale', 'Flat Adjustment'],
				reqd: 1,
				default: 'Flat Adjustment',
			},
			{
				fieldname: 'value',
				fieldtype: 'Float',
				label: __('Value'),
				reqd: 1,
				description: __('The factor to scale by, or the marks to add.'),
			},
			{
				fieldname: 'reason',
				fieldtype: 'Small Text',
				label: __('Reason'),
				reqd: 1,
				description: __('Approved along with the marks, so say what prompted it.'),
			},
		],
		primary_action_label: __('Apply'),
		primary_action: (values) => {
			sheet_call(frm, 'apply_moderation', values).then((done) => {
				dialog.hide()
				if (done && done.adjusted) {
					frappe.show_alert({
						message: __('{0} marks adjusted, average {1} to {2}', [
							done.adjusted,
							done.average_before.toFixed(1),
							done.average_after.toFixed(1),
						]),
						indicator: 'green',
					})
				}
				frm.reload_doc()
			})
		},
	})
	if (fixed) {
		dialog.set_values(fixed)
		dialog.set_df_property('moderation_method', 'read_only', 1)
		dialog.set_df_property('value', 'read_only', 1)
	}
	dialog.show()
}

function clear_moderation(frm) {
	frappe.confirm(__('Put the raw marks back?'), () => {
		sheet_call(frm, 'clear_moderation').then(() => frm.reload_doc())
	})
}

function return_for_correction(frm) {
	const dialog = new frappe.ui.Dialog({
		title: __('Return for Correction'),
		fields: [
			{
				fieldname: 'reason',
				fieldtype: 'Small Text',
				label: __('Reason'),
				reqd: 1,
				description: __('Recorded on the sheet, so the lecturer knows what to fix.'),
			},
		],
		primary_action_label: __('Return'),
		primary_action: ({ reason }) => {
			frappe.call({
				method:
					'education_extension.education_extension.doctype.course_mark_sheet.course_mark_sheet.return_for_correction',
				args: { name: frm.doc.name, reason: reason },
				callback: () => {
					dialog.hide()
					frm.reload_doc()
				},
			})
		},
	})
	dialog.show()
}

// ---------------------------------------------------------------------------
// Mark entry grid: students down, assessments across
//
// The child-table grid pages at fifty rows, and a course of eighty students
// across eight assessments is six hundred and fifty rows — fourteen pages of
// scrolling to enter one column of marks. This lays the sheet out the way a
// mark sheet is actually read, a row per student, and keeps the keyboard on the
// numbers.
//
// A cell takes a mark, or "a" for absent, or nothing at all where a mark has
// not been awarded yet. Only the cells that changed are sent back.
// ---------------------------------------------------------------------------

const ABSENT_INPUT = /^(a|abs|absent|-)$/i

// Both grids are wider than the screen -- a course can carry eight assessments
// and the QA view adds the totals and the comment -- so scrolling right takes
// the student number and the name off the left edge and leaves a row of numbers
// belonging to nobody. Holding the two identifying columns still is what makes
// a mark on the right of the sheet readable.
//
// Addressed by position rather than by a class on every cell: both tables put
// the number first and the name second, and the frozen columns are the two that
// say who the row is about.
const FROZEN_COLUMN = 96
const FROZEN_STYLE_ID = 'ee-frozen-columns'

function ensure_frozen_style() {
	if (document.getElementById(FROZEN_STYLE_ID)) return

	const style = document.createElement('style')
	style.id = FROZEN_STYLE_ID
	style.textContent = `
		.ee-frozen th:nth-child(-n + 2),
		.ee-frozen td:nth-child(-n + 2) {
			position: sticky;
			/* Opaque, or the marks scroll underneath and show through. */
			background: var(--fg-color);
		}
		.ee-frozen th:nth-child(1),
		.ee-frozen td:nth-child(1) {
			left: 0;
			width: ${FROZEN_COLUMN}px;
			min-width: ${FROZEN_COLUMN}px;
			max-width: ${FROZEN_COLUMN}px;
		}
		.ee-frozen th:nth-child(2),
		.ee-frozen td:nth-child(2) {
			left: ${FROZEN_COLUMN}px;
			/* A collapsed border is painted by the cell that scrolls under this
			   one, so the edge is drawn here instead and cannot be covered. */
			box-shadow: 1px 0 0 var(--border-color);
		}
		.ee-frozen tbody td:nth-child(-n + 2) {
			z-index: 2;
		}
		/* Above both the sticky header row and the sticky columns, since the two
		   corner cells are part of each. */
		.ee-frozen thead th:nth-child(-n + 2) {
			top: 0;
			z-index: 3;
		}
	`
	document.head.appendChild(style)
}

function render_mark_entry(frm) {
	const field = frm.get_field('mark_entry')
	if (!field) return

	// `.empty()` takes the cells away but leaves the delegated handlers bound to
	// the wrapper itself, so every refresh used to add another set and a mark
	// typed once was recorded twice over. Taken off by namespace rather than with
	// a bare .off(), which would also unbind anything Frappe has put here.
	const $wrapper = $(field.wrapper).empty().off('.ee-marks')
	const entries = frm.doc.entries || []

	if (!entries.length) {
		$wrapper.html(
			'<div class="text-muted" style="padding:12px 0">' +
				__('No marks to enter yet. Generate Entries builds the sheet from the course mark scheme.') +
				'</div>',
		)
		return
	}

	// How a class is named is a Marking Settings question, so the names come from
	// the server rather than off `entry.student_name`: that is the name as it was
	// captured when the sheet was generated, and a setting about what is shown
	// has to take effect on sight. The QA review below has always drawn this way.
	sheet_call(frm, 'student_names').then((names) => draw_mark_entry(frm, $wrapper, names || {}))
}

function draw_mark_entry(frm, $wrapper, names) {
	const entries = frm.doc.entries || []
	const editable = ENTRY_STATES.includes(frm.doc.workflow_state) && frm.doc.docstatus === 0
	const students = []
	const assessments = []
	const cells = {}

	for (const entry of entries) {
		if (!students.some((student) => student.id === entry.student)) {
			students.push({
				id: entry.student,
				name: names[entry.student] || entry.student_name || entry.student,
			})
		}
		if (!assessments.includes(entry.assessment_group)) assessments.push(entry.assessment_group)
		cells[entry.student + '|' + entry.assessment_group] = entry
	}

	const escape = frappe.utils.escape_html
	const changed = new Map()

	// A supplementary sheet is one paper standing in for an exam, not a course,
	// so it has no semester or final mark of its own to show.
	const totals_apply = frm.doc.sitting !== 'Supplementary'

	const header =
		assessments
			.map((name) => '<th class="text-center" style="min-width:88px">' + escape(name) + '</th>')
			.join('') +
		(totals_apply
			? '<th class="text-center" style="min-width:72px">' + __('DP') + '</th>' +
			  '<th class="text-center" style="min-width:88px">' + __('Final Mark') + '</th>'
			: '')

	const body = students
		.map((student, row) => {
			const columns = assessments
				.map((assessment, column) => {
					const entry = cells[student.id + '|' + assessment]
					if (!entry) return '<td></td>'

					let value = ''
					if (entry.status === 'Marked') value = entry.raw_score
					else if (entry.status === 'Absent') value = 'A'

					return (
						'<td style="padding:2px">' +
						'<input type="text" class="form-control input-sm mark-cell text-center"' +
						' data-student="' + escape(student.id) + '"' +
						' data-assessment="' + escape(assessment) + '"' +
						' data-max="' + (entry.maximum_score || 100) + '"' +
						' data-row="' + row + '" data-col="' + column + '"' +
						' value="' + value + '"' + (editable ? '' : ' readonly') + '>' +
						'</td>'
					)
				})
				.join('')

			// Worked out by the server from the marks on the left, including the
			// ones typed but not saved. Read-only because they are not a mark
			// anybody enters -- they are what the entered marks come to.
			const totals = totals_apply
				? '<td class="text-center total-cell text-muted" data-kind="dp"' +
				  ' data-student="' + escape(student.id) + '">&ndash;</td>' +
				  '<td class="text-center total-cell text-muted" data-kind="final_mark"' +
				  ' data-student="' + escape(student.id) + '">&ndash;</td>'
				: ''

			return (
				'<tr><td class="text-muted small" style="white-space:nowrap">' + escape(student.id) + '</td>' +
				'<td style="white-space:nowrap">' + escape(student.name) + '</td>' +
				columns +
				totals +
				'</tr>'
			)
		})
		.join('')

	ensure_frozen_style()
	$wrapper.html(
		'<div class="mark-entry">' +
			'<div class="flex justify-between align-center" style="margin-bottom:8px">' +
				'<div class="text-muted small mark-entry-status"></div>' +
				'<button class="btn btn-primary btn-sm mark-entry-save"' + (editable ? '' : ' disabled') + '>' +
					__('Save Marks') +
				'</button>' +
			'</div>' +
			'<div style="overflow:auto;max-height:60vh;border:1px solid var(--border-color)">' +
				'<table class="table table-bordered table-condensed ee-frozen" style="margin:0">' +
					'<thead style="position:sticky;top:0;background:var(--fg-color);z-index:1"><tr>' +
						'<th>' + __('Student') + '</th>' +
						'<th style="min-width:180px">' + __('Name') + '</th>' +
						header +
					'</tr></thead>' +
					'<tbody>' + body + '</tbody>' +
				'</table>' +
			'</div>' +
			'<div class="text-muted small" style="margin-top:6px">' +
				__('Type a mark, or "a" for absent. An empty cell has not been marked yet. Enter moves down the column.') +
			'</div>' +
		'</div>',
	)

	const $status = $wrapper.find('.mark-entry-status')
	const $save = $wrapper.find('.mark-entry-save')

	// The totals come from the server, which is the only place the weightings
	// live. Working them out here would put a second copy of the course mark
	// scheme in the browser, and the two would drift -- the portal's grades page
	// was rebuilt for exactly that reason.
	//
	// Debounced, because a lecturer entering a column of eighty marks would
	// otherwise ask eighty times. The cells typed but not yet saved go with the
	// request, so what is shown is what is on screen, not what was last saved.
	let totals_pending = null
	let totals_failed = false
	function refresh_totals() {
		if (!totals_apply) return
		clearTimeout(totals_pending)
		totals_pending = setTimeout(() => {
			sheet_call(frm, 'mark_totals', { changes: [...changed.values()] })
				.then((message) => {
					const totals = message || {}
					totals_failed = false
					$wrapper.find('.total-cell').each(function () {
						const $cell = $(this)
						const row = totals[$cell.attr('data-student')]
						const kind = $cell.attr('data-kind')
						const value = row && row[kind]
						// A dash is what the server sends for a mark it cannot
						// work out yet, so it is left reading as one.
						let text = value && value !== '-' ? value + '%' : '–'
						// Under special dispensation, what the marks came to
						// before the cap, so the lecturer is not left wondering
						// why a strong student reads 50.
						if (kind === 'final_mark' && row && row.uncapped_final_mark) {
							text += ' (' + row.uncapped_final_mark + '%)'
						}
						$cell.text(text)
						$cell.toggleClass('text-muted', !value || value === '-')
					})
				})
				.catch((error) => {
					// A failed total is not a reason to interrupt mark entry, but
					// it must not look like one either: a dash here is what an
					// unmarked student shows, so failing quietly would read as
					// "no marks yet" and be invisible. Said once, in the status
					// line, and left in the console to be looked at.
					console.error('mark totals', error)
					totals_failed = true
					$wrapper.find('.total-cell').text('?').removeClass('text-muted')
					update_status()
				})
		}, 400)
	}

	refresh_totals()

	function update_status() {
		const total = frm.doc.entries.length
		const outstanding = frm.doc.entries.filter((entry) => entry.status === 'Not Marked').length
		let text = __('{0} of {1} entered', [total - outstanding, total])
		if (changed.size) text += ' &middot; <b>' + __('{0} unsaved', [changed.size]) + '</b>'
		if (totals_failed) {
			text +=
				' &middot; <span class="text-danger">' +
				__('The DP and final mark could not be worked out.') +
				'</span>'
		}
		$status.html(text)
		$save.prop('disabled', !editable || !changed.size)
	}

	$wrapper.on('change.ee-marks', '.mark-cell', function () {
		const $input = $(this)
		const parsed = parse_mark($input.val(), Number($input.attr('data-max')))

		// A cell that cannot be read says so rather than saving a guess.
		$input.css('border-color', parsed ? '' : 'var(--red-500)')
		if (!parsed) return

		// .attr() rather than .data(): jQuery reads a numeric-looking student id
		// as a Number, and the sheet holds it as a string.
		const student = $input.attr('data-student')
		const assessment = $input.attr('data-assessment')

		changed.set(student + '|' + assessment, {
			student: student,
			assessment_group: assessment,
			status: parsed.status,
			raw_score: parsed.raw_score,
		})
		update_status()
		refresh_totals()
	})

	// Enter and the arrows move down the column, which is how a column of marks
	// gets entered without reaching for the mouse.
	$wrapper.on('keydown.ee-marks', '.mark-cell', function (event) {
		let step = 0
		if (event.key === 'Enter' || event.key === 'ArrowDown') step = 1
		else if (event.key === 'ArrowUp') step = -1
		if (!step) return

		event.preventDefault()
		const row = Number($(this).attr('data-row')) + step
		const $next = $wrapper.find(
			'.mark-cell[data-row="' + row + '"][data-col="' + $(this).attr('data-col') + '"]',
		)
		if ($next.length) $next.trigger('focus').trigger('select')
	})

	$save.on('click', () => {
		if (!changed.size) return
		$save.prop('disabled', true)

		// The totals call waiting on the last keystroke is about to be answered
		// by the save's own refresh, and letting it go would leave two requests
		// racing to paint the same cells -- the older one sometimes landing last
		// and putting the totals back to what they were before the save.
		clearTimeout(totals_pending)

		sheet_call(frm, 'save_marks', { changes: [...changed.values()] })
			.then((done) => {
				changed.clear()
				refresh_totals()
				if (done && done.ignored) {
					frappe.msgprint({
						title: __('Some marks were not saved'),
						message: __(
							'{0} of {1} changes did not match a row on this sheet and were ignored.',
							[done.ignored, done.ignored + done.applied],
						),
						indicator: 'red',
					})
				} else if (done) {
					frappe.show_alert({
						message: __('{0} saved, {1} still to enter', [
							done.applied,
							done.outstanding,
						]),
						indicator: done.outstanding ? 'orange' : 'green',
					})
				}
				// Said out loud rather than left to be noticed. The adjustment
				// was worked out from marks that have just changed, so it comes
				// off — and a moderation that disappears quietly is how a sheet
				// gets approved by someone who thinks it is still adjusted.
				// Same reasoning as the moderation notice below: a student may
				// already have seen this semester mark, so it going away is not
				// something to discover later.
				if (done && done.semester_mark_withdrawn) {
					frappe.msgprint({
						title: __('Semester mark withdrawn'),
						message: __(
							'The semester mark had been signed off and a coursework mark has just changed, so the sign-off came off with it. Students cannot see the semester mark until it is signed off again.',
						),
						indicator: 'orange',
					})
				}
				if (done && done.moderation_withdrawn) {
					frappe.msgprint({
						title: __('Moderation removed'),
						message: __(
							'This sheet had been moderated. Changing a mark takes the adjustment off, because it was worked out from the marks as they were. The raw marks stand; moderate again before approving.',
						),
						indicator: 'orange',
					})
				}
				frm.reload_doc()
			})
			.catch(() => $save.prop('disabled', false))
	})

	update_status()
}

// A cell holds a mark, an absence, or nothing yet. Anything else returns null so
// the cell can be flagged instead of guessed at.
function parse_mark(value, maximum) {
	const text = (value || '').trim()
	if (!text) return { status: 'Not Marked', raw_score: 0 }
	if (ABSENT_INPUT.test(text)) return { status: 'Absent', raw_score: 0 }

	const score = Number(text)
	if (Number.isNaN(score) || score < 0 || score > maximum) return null
	return { status: 'Marked', raw_score: score }
}

// ---------------------------------------------------------------------------
// QA review: the sheet in the shape the Course Results report shows it
//
// Once the marks are in, the sheet stops being a grid to fill and becomes a set
// of results to read: every score, the semester mark, the final mark and the
// comment, a row per student. The marks are not editable here — they are what
// is under review — but the comments are, because deciding a mark is sound and
// deciding what to call it is one job.
// ---------------------------------------------------------------------------

const REVIEW_STATES = ['Submitted for Checking', 'Checked', 'Moderated', 'Approved', 'Released']

let remark_codes = null

function get_remark_codes() {
	if (remark_codes) return Promise.resolve(remark_codes)
	return frappe
		.call('education_extension.education_extension.marking.get_remark_codes')
		.then((r) => (remark_codes = r.message || []))
}

function render_qa_review(frm) {
	const field = frm.get_field('qa_review')
	if (!field) return

	// Namespaced off for the same reason the entry grid does it: the comment
	// handler is delegated to this wrapper and `.empty()` leaves it bound.
	const $wrapper = $(field.wrapper).empty().off('.ee-qa')
	if (!REVIEW_STATES.includes(frm.doc.workflow_state)) {
		$wrapper.html(
			'<div class="text-muted" style="padding:12px 0">' +
				__('Available once the sheet has been submitted for checking.') +
				'</div>',
		)
		return
	}

	sheet_call(frm, 'qa_review').then((review) => {
		if (!review) return
		draw_qa_table(frm, $wrapper, review)
	})
}

function draw_qa_table(frm, $wrapper, data) {
	const escape = frappe.utils.escape_html
	const editable = frm.doc.docstatus === 0
	const mode = data.mode

	// A supplementary is one paper: its mark and its comment, and nothing that
	// belongs to the course as a whole.
	if (mode === 'supplementary') {
		return draw_supplementary_table(frm, $wrapper, data, editable)
	}

	// Main and aegrotat read the same, because an aegrotat paper is only
	// meaningful as part of the result it completes. The difference is that the
	// marks sat on this sheet are pointed out.
	const coursework = data.criteria.filter((c) => c.component === 'Coursework')
	const examination = data.criteria.filter((c) => c.component !== 'Coursework')
	const aegrotat = mode === 'aegrotat'

	const head = []
		.concat(
			['<th>' + __('Student') + '</th>'],
			['<th style="min-width:200px">' + __('Name') + '</th>'],
			coursework.map((c) => '<th class="text-center">' + escape(c.assessment_group) + '</th>'),
			['<th class="text-center">' + __('Semester Mark') + '</th>'],
			examination.map((c) => '<th class="text-center">' + escape(c.assessment_group) + '</th>'),
			[
				'<th class="text-center">' + __('Final Mark') + '</th>',
				'<th class="text-center">' + __('Remark') + '</th>',
			],
		)
		.join('')

	const cell = (value, sat_here) => {
		if (value === '-') return '<td class="text-center text-muted">-</td>'
		const shown = escape(String(value))
		return sat_here
			? '<td class="text-center" style="background:var(--bg-light-blue)" title="' +
					__('Sat at the aegrotat sitting') +
					'"><b>' + shown + '</b> <span class="text-muted small">A</span></td>'
			: '<td class="text-center">' + shown + '</td>'
	}

	// The capped mark, with what it came to before the cap beside it.
	const final_cell = (row) => {
		if (!row.uncapped_final_mark) return cell(row.final_mark)
		return (
			'<td class="text-center" title="' +
			__('Capped under special dispensation') +
			'">' + escape(String(row.final_mark)) +
			' <span class="text-muted small">(' + escape(String(row.uncapped_final_mark)) + ')</span></td>'
		)
	}

	const body = data.rows
		.map((row) => {
			const sat = new Set(row.aegrotat || [])
			const outstanding = row.missing && row.missing.length
			return (
				'<tr' + (outstanding ? ' class="text-danger"' : '') + '>' +
				'<td class="text-muted small" style="white-space:nowrap">' + escape(row.student) + '</td>' +
				'<td style="white-space:nowrap">' + escape(row.student_name) +
				(outstanding
					? ' <span class="text-danger small">(' +
						__('missing {0}', [escape(row.missing.join(', '))]) + ')</span>'
					: '') +
				'</td>' +
				coursework
					.map((c) => cell(row.scores[c.assessment_group], sat.has(c.assessment_group)))
					.join('') +
				cell(row.dp) +
				examination
					.map((c) => cell(row.scores[c.assessment_group], sat.has(c.assessment_group)))
					.join('') +
				final_cell(row) +
				comment_cell(row.student, row.remark, false, editable) +
				'</tr>'
			)
		})
		.join('')

	const notes = [
		aegrotat
			? __('Marks sat at this sitting are shaded; the rest come from the main sheet.')
			: data.moderated
				? __('Showing moderated marks.')
				: '',
		data.rows.some((row) => row.uncapped_final_mark)
			? __('Final marks are capped under special dispensation; the mark before the cap is in brackets.')
			: '',
	]
	const note = notes.filter(Boolean).join(' ')

	$wrapper.html(qa_shell(data, head, body, note))
	bind_comment_links(frm, $wrapper, editable)
}

function draw_supplementary_table(frm, $wrapper, data, editable) {
	const escape = frappe.utils.escape_html
	const head =
		'<th>' + __('Student') + '</th>' +
		'<th style="min-width:200px">' + __('Name') + '</th>' +
		'<th class="text-center">' + __('Supplementary Mark') + '</th>' +
		'<th class="text-center">' + __('Supp Remark') + '</th>'

	const body = data.rows
		.map((row) => {
			const outstanding = row.missing && row.missing.length
			return (
				'<tr' + (outstanding ? ' class="text-danger"' : '') + '>' +
				'<td class="text-muted small" style="white-space:nowrap">' + escape(row.student) + '</td>' +
				'<td style="white-space:nowrap">' + escape(row.student_name) + '</td>' +
				(row.supplementary === '-'
					? '<td class="text-center text-muted">-</td>'
					: '<td class="text-center">' + escape(String(row.supplementary)) + '</td>') +
				comment_cell(row.student, row.supp_remark, true, editable) +
				'</tr>'
			)
		})
		.join('')

	$wrapper.html(qa_shell(data, head, body, ''))
	bind_comment_links(frm, $wrapper, editable)
}

function comment_cell(student, value, supplementary, editable) {
	return (
		'<td class="text-center">' +
		'<a class="qa-comment" data-student="' + frappe.utils.escape_html(student) + '"' +
		' data-supplementary="' + (supplementary ? 1 : 0) + '">' +
		(value
			? '<b>' + frappe.utils.escape_html(value) + '</b>'
			: editable
				? __('add')
				: '—') +
		'</a></td>'
	)
}

function qa_shell(data, head, body, note) {
	const commented = data.rows.filter((r) => r.remark || r.supp_remark).length
	const outstanding = data.rows.filter((r) => r.missing && r.missing.length).length

	ensure_frozen_style()
	return (
		'<div class="qa-review">' +
			'<div class="text-muted small" style="margin-bottom:8px">' +
				__('{0} students &middot; {1} commented &middot; {2} outstanding', [
					data.rows.length, commented, outstanding,
				]) +
				(note ? ' &middot; ' + note : '') +
			'</div>' +
			'<div style="overflow:auto;max-height:60vh;border:1px solid var(--border-color)">' +
				'<table class="table table-bordered table-condensed ee-frozen" style="margin:0">' +
					'<thead style="position:sticky;top:0;background:var(--fg-color);z-index:1"><tr>' +
						head +
					'</tr></thead><tbody>' + body + '</tbody>' +
				'</table>' +
			'</div>' +
		'</div>'
	)
}

function bind_comment_links(frm, $wrapper, editable) {
	$wrapper.on('click.ee-qa', '.qa-comment', function () {
		if (!editable) return
		edit_comment(frm, $(this).attr('data-student'), $(this).attr('data-supplementary') === '1')
	})
}

// Comments are stored as Academic Remarks against the course and term, the same
// records the printed report reads, so nothing has to be copied across on
// approval.
function edit_comment(frm, student, supplementary) {
	const doctype = supplementary ? 'Supplementary Academic Remark' : 'Academic Remark'
	const fieldname = supplementary ? 'supp_remark' : 'remark'
	const keys = {
		student: student,
		course: frm.doc.course,
		academic_year: frm.doc.academic_year,
		academic_term: frm.doc.academic_term,
	}

	Promise.all([get_remark_codes(), frappe.db.get_value(doctype, keys, [fieldname])]).then(
		([codes, res]) => {
			const existing = (res && res.message) || {}
			frappe.prompt(
				[
					{
						fieldname: fieldname,
						fieldtype: 'Select',
						label: __('Comment'),
						options: [''].concat(codes).join('\n'),
						default: existing[fieldname] || '',
					},
				],
				(values) => {
					const comment = values[fieldname] || ''
					const done = () => {
						frappe.show_alert({ message: __('Comment saved'), indicator: 'green' })
						render_qa_review(frm)
					}
					frappe.call({
						method: 'education_extension.education_extension.marking.set_course_remark',
						args: {
							student: student,
							course: frm.doc.course,
							academic_year: frm.doc.academic_year,
							academic_term: frm.doc.academic_term,
							comment: comment,
							supplementary: supplementary ? 1 : 0,
						},
						callback: (r) => {
							if (!r.exc) done()
						},
					})
				},
				__('Comment for {0}', [student]),
				__('Save'),
			)
		},
	)
}
