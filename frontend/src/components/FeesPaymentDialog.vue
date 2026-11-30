<template>
  <div>
    <Dialog
      :options="{
        title: 'Pay Fees',
        actions: [{ label: 'Save', variant: 'solid' }],
      }"
      :modelValue="modelValue"
      @update:modelValue="emits('update:modelValue', $event)"
    >
      <template #body-content>
        <div class="flex flex-col gap-4">
          <div v-for="section in allFields" :key="section.section">
            <div class="grid grid-cols-2 gap-4">
              <div
                v-for="field in section.fields"
                :key="field.name"
                :class="field.hidden && 'hidden'"
              >
                <div class="mb-2 text-sm text-gray-600">{{ field.label }}</div>
                <FormControl
                  v-if="
                    field.name === 'mobile_number' || field.name === 'email'
                  "
                  :type="field.type"
                  v-model="billingDetails[field.name]"
                  :placeholder="field.placeholder"
                  :disabled="field.readonly"
                  @change="validateFields()"
                />
                <FormControl
                  v-else
                  :type="field.type"
                  v-model="billingDetails[field.name]"
                  :placeholder="field.placeholder"
                  :disabled="field.readonly"
                  @change="validateFields()"
                />
                <ErrorMessage
                  v-if="field.name === 'mobile_number' && !isMobilePresent"
                  message="Mobile number is required"
                  class="pt-2"
                />
                <ErrorMessage
                  v-if="field.name === 'email' && !isEmailPresent"
                  message="Email is Required"
                  class="pt-2"
                />
              </div>
            </div>
          </div>
        </div>
      </template>
      <template #actions="{ close }">
        <div class="flex flex-row-reverse gap-2">
          <Button
            class="w-48 h-7"
            variant="solid"
            @click="openPaymentGateway(close)"
            icon-left="external-link"
            :loading="paymentOptions.loading"
            label="Proceed to Payment"
          />
        </div>
      </template>
    </Dialog>
  </div>
</template>
<script setup>
import { onMounted, reactive, ref, watch } from 'vue'
import { FormControl, Dialog, createResource, ErrorMessage } from 'frappe-ui'
import { createToast } from '../utils'

const props = defineProps({
  modelValue: {
    type: Boolean,
    required: false,
  },
  student: {
    type: Object,
    required: true,
  },
  row: {
    type: Object,
    required: true,
  },
})
const emits = defineEmits(['update:modelValue', 'success'])

const CHECKOUT_SRC = 'https://checkout.razorpay.com/v1/checkout.js'

// One load for the life of the page, and something to wait on. This used to
// append a fresh <script> on every mount -- a tag per dialog opened, none of
// them ever removed -- and then reach for `Razorpay` as a bare global when the
// pay button was pressed. If the script had not arrived, or an ad blocker or a
// CSP had stopped it, that threw a ReferenceError inside a resource callback,
// where nothing shows it: the button simply did nothing, every time, with no
// message and no way for the student to tell why.
let checkoutLoader = null

function loadCheckout() {
  if (window.Razorpay) return Promise.resolve(window.Razorpay)
  if (checkoutLoader) return checkoutLoader

  checkoutLoader = new Promise((resolve, reject) => {
    const existing = document.querySelector(`script[src="${CHECKOUT_SRC}"]`)
    const script = existing || document.createElement('script')

    script.addEventListener('load', () =>
      window.Razorpay
        ? resolve(window.Razorpay)
        : reject(new Error('Razorpay checkout loaded but did not register')),
    )
    script.addEventListener('error', () => {
      // Cleared so a later attempt can try again: the connection may be back,
      // and a student left on a dead button has nothing else to try.
      checkoutLoader = null
      reject(new Error('Razorpay checkout could not be loaded'))
    })

    if (!existing) {
      script.src = CHECKOUT_SRC
      script.async = true
      document.body.appendChild(script)
    }
  })

  return checkoutLoader
}

// Started early so it is usually there by the time anyone presses pay, but
// waited on below rather than assumed.
onMounted(() => {
  loadCheckout().catch(() => {})
})

// The invoice is passed in with each request rather than read off `props.row`
// when the request is made. Reading the prop live is what let the payment go to
// whichever invoice the dialog had last been given, whatever it was showing.
const paymentOptions = createResource({
  url: 'education.education.billing.get_payment_options',
  makeParams(values) {
    return {
      doctype: 'Sales Invoice',
      docname: values.invoice,
      phone: billingDetails.mobile_number,
      country: billingDetails.country,
    }
  },
})

const paymentSuccessResource = createResource({
  url: 'education.education.billing.handle_payment_success',
})

const paymentFailureResource = createResource({
  url: 'education.education.billing.handle_payment_failure',
})

function openPaymentGateway(close) {
  if (!billingDetails.mobile_number || !billingDetails.email) {
    validateFields()
    return
  }
  // Fixed here, once: the order, the checkout and the record of how it went all
  // name the invoice whose Pay Now opened this, even if the dialog is handed
  // another while the checkout window is open.
  const invoice = props.row.invoice
  paymentOptions.submit(
    { invoice },
    {
      onSuccess(data) {
        data.handler = (response) => {
          handleSuccess(response, close, invoice)
        }

        loadCheckout()
          .then((Razorpay) => {
            const rzp = new Razorpay(data)
            rzp.open()
            rzp.on('payment.failed', (response) =>
              handleFailure(response, invoice),
            )
            rzp.on('payment.success', (response) =>
              handleSuccess(response, close, invoice),
            )
          })
          .catch((err) => {
            showError(err, 'The payment window could not be opened.')
          })
      },
      onError(err) {
        showError(err)
      },
    }
  )
}

function validateFields() {
  if (!billingDetails.mobile_number) {
    isMobilePresent.value = false
  }
  if (!billingDetails.email) {
    isEmailPresent.value = false
  }

  if (billingDetails.mobile_number && !billingDetails.email) {
    isMobilePresent.value = true
    isEmailPresent.value = false
  }
  if (billingDetails.email && !billingDetails.mobile_number) {
    isEmailPresent.value = true
    isMobilePresent.value = false
  }
  if (billingDetails.email && billingDetails.mobile_number) {
    isEmailPresent.value = true
    isMobilePresent.value = true
  }
}

function handleSuccess(response, close, invoice) {
  paymentSuccessResource.submit(
    {
      response: response,
      against_invoice: invoice,
      billing_details: { ...billingDetails },
    },
    {
      onSuccess(data) {
        // Told first: closing hands the invoice back to the page, which then
        // takes this dialog away.
        emits('success')
        close()
      },
      onError(err) {
        showError(err)
      },
    }
  )
}

function handleFailure(response, invoice) {
  paymentFailureResource.submit(
    {
      response: response,
      against_invoice: invoice,
      billing_details: { ...billingDetails },
    },
    {
      onError(err) {
        showError(err)
      },
    }
  )
}

function showError(err, message) {
  console.log(err)
  createToast({
    // Said specifically where there is something specific to say. "Something
    // went wrong" about a payment, with no detail, tells a student nothing
    // about whether their money moved.
    message: message || 'Something went wrong',
    icon: 'x',
    iconClasses: 'text-red-600',
  })
}

// const isMobilePresent = computed(() => billingDetails.mobile_number ? true : false)
// const isEmailPresent = computed(() => billingDetails.email ? true : false)
const isMobilePresent = ref(true)
const isEmailPresent = ref(true)

// What the dialog shows for this invoice. Built from the props each time
// rather than copied from them once: copied once, the amount, programme and
// anything typed stayed with the first invoice the dialog was opened for.
function initialDetails() {
  return {
    invoice: props.row.invoice || '',
    program: props.row.program || '',
    student: props.student.student_name || '',
    amount: props.row.amount || '',
    id: props.student.name || '',
    mobile_number: '',
    email: props.student.student_email_id || '',
    address_line_1: props.student.address_line_1 || '',
    address_line_2: props.student.address_line_2 || '',
    city: props.student.city || '',
    state: props.student.state || '',
    country: props.student.country || '',
    pincode: props.student.pincode || '',
  }
}

const billingDetails = reactive(initialDetails())

function reset() {
  Object.assign(billingDetails, initialDetails())
  isMobilePresent.value = true
  isEmailPresent.value = true
}

// A different invoice, or the dialog closing, starts it over.
watch(() => props.row?.invoice, reset)
watch(
  () => props.modelValue,
  (open) => {
    if (!open) reset()
  },
)

const allFields = [
  {
    section: 'Student Details',
    fields: [
      {
        label: 'Student',
        name: 'student',
        type: 'data',
        readonly: true,
      },
      {
        label: 'Student ID',
        name: 'id',
        type: 'data',
        readonly: true,
      },
      {
        label: 'Invoice',
        name: 'invoice',
        type: 'data',
        readonly: true,
      },
      {
        label: 'Amount',
        name: 'amount',
        type: 'data',
        readonly: true,
      },
      {
        label: 'Program',
        name: 'program',
        type: 'data',
        readonly: true,
      },
      {
        label: 'Mobile Number',
        name: 'mobile_number',
        type: 'data',
      },
      {
        label: 'Email',
        name: 'email',
        type: 'data',
      },
    ],
  },
  {
    section: 'Student Address',
    fields: [
      {
        label: 'Address Line 1',
        name: 'address_line_1',
        type: 'data',
      },
      {
        label: 'Address Line 2',
        name: 'address_line_2',
        type: 'data',
      },
      {
        label: 'City',
        name: 'city',
        type: 'data',
      },
      {
        label: 'State',
        name: 'state',
        type: 'data',
      },
      {
        label: 'Country',
        name: 'country',
        type: 'data',
      },
      {
        label: 'Pincode',
        name: 'pincode',
        type: 'data',
      },
    ],
  },
]
</script>
