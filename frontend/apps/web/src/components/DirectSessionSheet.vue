<script setup lang="ts">
/**
 * Collects the buyer's account session for an `upstream_direct` product: the supplier applies the
 * plan to the buyer's own account, which needs this text once. It is handed to the parent in
 * memory, sent with the order, sealed by the server and deleted when the order ends. Nothing is
 * stored in the browser.
 *
 * A paste is taken out of the text box at once and replaced by a short confirmation (account,
 * plan, validity). The long token text is never rendered: some browser extensions freeze the page
 * while scanning kilobytes of text in a text box, and the token stays off the screen.
 *
 * The session may also arrive as a FILE (owner ask R3): a .txt, .json or Word .docx chosen with the
 * button or dropped on the box. It is read in the browser (`lib/credentialFile.ts`) into the same
 * holder and through the same checks; nothing more is uploaded and the file is not kept.
 */
import { computed, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import type { DirectProduct } from '@24goods/shared'
import { api } from '../api'
import { ACCEPT_FILES } from '../lib/credentialKinds'
import type { FileProblem } from '../lib/credentialFile'
import { isPreflightRefusal, preflightRefusal } from '../lib/preflightText'
import { errorText } from '../ui'
import { onPhone } from '../lib/device'
import { sessionHowStep, summariseSession, type SessionSummary } from '../lib/sessionSummary'
import { GOOGLE_HELPER_URL } from '../lib/siteLinks'
import SiteText from './SiteText.vue'

/**
 * `precheck` (issue #191): start the account check at the paste instead of at "Place order", where the
 * buyer would wait for all of it. A refusal is shown right here; a check that could not run is left
 * to the order, which repeats it.
 * `check`: the session is read only to check half-price eligibility (not applied to an order)
 */
const props = defineProps<{ show: boolean; productId: string | null; known?: DirectProduct | null; purpose?: 'order' | 'check'; variantId?: string | null; precheck?: boolean }>()
const emit = defineEmits<{ 'update:show': [v: boolean]; confirm: [session: string, share: boolean] }>()
/** owner rule 2026-11-18: the buyer may let support see the session if the top-up fails (ticked by default) */
const share = ref(true)
const { t, locale } = useI18n()
const text = ref('')
const kind = ref<DirectProduct | null>(null)
const SESSION_URL = 'https://chatgpt.com/api/auth/session'
/** longer input (a paste the paste event missed, a drop) is taken out of the box as well */
const TAKE_AT = 200
let held = '' // the pasted session: plain variable, never reactive, never rendered
const summary = ref<SessionSummary | null>(null)
const checking = ref<'idle' | 'busy' | 'passed'>('idle')
const refusal = ref<string | null>(null)
let checkNo = 0 // a check of an earlier paste must not speak for the current one
const ready = computed(() => (summary.value ? !summary.value.problem && !refusal.value : text.value.trim().length >= 8))
const how = computed(() => sessionHowStep(kind.value))
const phone = onPhone()
/** file input (R3): what went wrong, which file it came from, and whether one is being read */
const fileProblem = ref<FileProblem | null>(null)
const fileName = ref('')
const reading = ref(false)
const dragging = ref(false)
const picker = ref<HTMLInputElement | null>(null)

function forget() {
  checkNo++
  checking.value = 'idle'
  refusal.value = null
  held = ''
  summary.value = null
  text.value = ''
  fileProblem.value = null
  fileName.value = ''
  dragging.value = false
}
function take(raw: string) {
  const v = raw.trim()
  text.value = ''
  if (!v) return
  held = v
  summary.value = summariseSession(v, kind.value)
  if (!summary.value.problem) void checkAccount(v)
}
async function checkAccount(session: string) {
  if (!props.precheck || !props.productId) return
  const no = ++checkNo
  checking.value = 'busy'
  try {
    await api.orders.directPrecheck(props.productId, props.variantId ?? null, session)
    if (no === checkNo) checking.value = 'passed'
  } catch (e) {
    if (no !== checkNo) return
    checking.value = 'idle'
    if (isPreflightRefusal(e) && e.code !== 'preflight_unavailable') refusal.value = preflightRefusal(e, t, locale.value, errorText).text
  }
}
function onPaste(e: ClipboardEvent) {
  const v = e.clipboardData?.getData('text/plain') ?? ''
  if (!v) return // nothing readable: let the browser paste, the input watch takes it
  e.preventDefault()
  take(v)
}
/**
 * Read one file into the holder. A file we cannot use is explained; the box stays empty.
 * The readers (and the .docx zip reader) are fetched only now, so they are not in the bundle every
 * buyer downloads. A failed fetch counts as unreadable: the buyer can still paste.
 */
async function takeFile(file: File) {
  fileProblem.value = null
  reading.value = true
  try {
    const { readCredentialFile } = await import('../lib/credentialFile')
    const read = await readCredentialFile(file)
    if (read.problem) {
      fileProblem.value = read.problem
      return
    }
    fileName.value = file.name.slice(0, 80) // shown back to the buyer; the text never is
    take(read.text)
  } catch {
    fileProblem.value = 'unreadable' // the only way here is a failed module fetch
  } finally {
    reading.value = false
  }
}
function onPick(e: Event) {
  const input = e.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = '' // so choosing the same file again fires `change` again
  if (file) void takeFile(file)
}
/** A drop carries either a file (desktop) or text; without this the browser would open the file. */
function onDrop(e: DragEvent) {
  dragging.value = false
  const file = e.dataTransfer?.files?.[0]
  if (file) return void takeFile(file)
  const dropped = e.dataTransfer?.getData('text/plain') ?? ''
  if (dropped) take(dropped)
}
watch(text, (v) => {
  if (v.length > TAKE_AT) take(v)
})
watch(
  () => props.show,
  async (v) => {
    forget() // every opening starts empty; closing forgets what was pasted
    share.value = true
    if (!v) return
    kind.value = props.known ?? null
    if (kind.value || !props.productId) return
    try {
      kind.value = (await api.product(props.productId)).direct_product ?? null
    } catch {
      kind.value = null // the generic explanation is shown
    }
  },
)
function confirm() {
  if (!ready.value) return
  const v = summary.value ? held : text.value.trim()
  forget()
  emit('confirm', v, share.value)
}
const size = (bytes: number) => (bytes < 1024 ? `${bytes} B` : `${(bytes / 1024).toFixed(1)} KB`)
const when = (ms: number) => new Intl.DateTimeFormat(locale.value, { dateStyle: 'medium', timeStyle: 'short' }).format(new Date(ms))
</script>

<template>
  <van-popup :show="show" position="bottom" round closeable safe-area-inset-bottom teleport="body" class="buy-sheet" @update:show="emit('update:show', $event)">
    <form class="sheet" @submit.prevent="confirm">
      <h2>{{ purpose === 'check' ? t('halfcheck.sessionTitle') : t('direct.title') }}</h2>
      <p class="lead">{{ purpose === 'check' ? t('halfcheck.sessionLead') : t('direct.lead') }}</p>
      <p v-if="phone" class="phone-note" role="note" data-testid="phone-note">{{ how === 'gpt' ? t('direct.phoneNoteGpt') : t('direct.phoneNote') }}</p>
      <ol class="how">
        <li v-if="how === 'gemini'">
          <SiteText :text="t('direct.how1gemini')" />
          <a :href="GOOGLE_HELPER_URL" target="_blank" rel="noopener" class="open-session" data-testid="helper-download">
            <span>↓ {{ t('direct.helperDownload') }}</span>
            <span class="url">google-cookie-exporter.zip</span>
          </a>
        </li>
        <li v-else>{{ t('direct.how1') }}</li>
        <li v-if="how === 'gemini'" data-testid="how-gemini"><SiteText :text="t('direct.how2gemini')" /></li>
        <!-- the ChatGPT session page is shown for ChatGPT and nothing else: an unknown kind gets
             the neutral step, never instructions for the wrong vendor -->
        <li v-else-if="how === 'gpt'">
          {{ t('direct.how2gpt') }}
          <a :href="SESSION_URL" target="_blank" rel="noopener noreferrer" class="open-session" data-testid="open-session-page">
            <span>{{ t('direct.openSessionPage') }}</span>
            <span class="url">https://chatgpt.com/api/auth/session</span>
          </a>
        </li>
        <li v-else>{{ t('direct.how2other') }}</li>
        <li>{{ t('direct.how3') }}</li>
      </ol>
      <label class="label" for="direct-session">{{ how === 'gemini' ? t('direct.labelGemini') : t('direct.label') }}</label>
      <div v-if="summary" class="held" :class="{ bad: summary.problem || refusal }" role="status" data-testid="session-summary">
        <p v-if="refusal" class="held-title" data-testid="precheck-refused"><SiteText :text="refusal" /></p>
        <template v-else-if="!summary.problem">
          <p class="held-title">{{ t('direct.received', { size: size(summary.bytes) }) }}</p>
          <p v-if="fileName" class="from-file" data-testid="from-file">{{ t('direct.fromFile', { name: fileName }) }}</p>
          <dl class="held-facts">
            <div v-if="summary.account">
              <dt>{{ t('direct.account') }}</dt>
              <dd>{{ summary.account }}</dd>
            </div>
            <div v-if="summary.plan">
              <dt>{{ t('direct.currentPlan') }}</dt>
              <dd>{{ summary.plan }}</dd>
            </div>
            <div v-if="summary.validUntil">
              <dt>{{ t('direct.validUntil') }}</dt>
              <dd>{{ when(summary.validUntil) }}</dd>
            </div>
          </dl>
          <p v-if="checking !== 'idle'" class="precheck" :class="checking" data-testid="precheck-state">
            <van-loading v-if="checking === 'busy'" size="14" />
            {{ checking === 'busy' ? t('direct.preflight.checking') : t('direct.preflight.passed') }}
          </p>
        </template>
        <p v-else class="held-title">{{ t(`direct.problem.${summary.problem}`) }}</p>
        <van-button plain round size="small" native-type="button" class="again" @click="forget">{{ t('direct.pasteAgain') }}</van-button>
      </div>
      <div
        v-else
        class="drop"
        :class="{ over: dragging }"
        @dragenter.prevent="dragging = true"
        @dragover.prevent="dragging = true"
        @dragleave="dragging = false"
        @drop.prevent="onDrop"
      >
        <textarea
          id="direct-session"
          v-model="text"
          class="area"
        rows="5"
        maxlength="65536"
        :placeholder="how === 'gemini' ? t('direct.placeholderGemini') : t('direct.placeholder')"
        autocomplete="off"
        autocapitalize="none"
        autocorrect="off"
          spellcheck="false"
          writingsuggestions="false"
          data-gramm="false"
          data-gramm_editor="false"
          data-enable-grammarly="false"
          data-lpignore="true"
          data-1p-ignore="true"
          data-bwignore="true"
          data-form-type="other"
          @paste="onPaste"
        />
        <!-- R3: the session often arrives as a file. Read in this browser, never uploaded as a file. -->
        <div class="file-row">
          <van-button plain round size="small" native-type="button" class="pick" :loading="reading" data-testid="pick-file" @click="picker?.click()">
            {{ reading ? t('direct.fileReading') : t('direct.chooseFile') }}
          </van-button>
          <p class="file-hint">{{ t('direct.fileHint') }}</p>
        </div>
        <input ref="picker" type="file" class="picker" :accept="ACCEPT_FILES" data-testid="file-input" @change="onPick" />
        <p v-if="fileProblem" class="file-bad" role="alert" data-testid="file-problem">{{ t(`direct.file.${fileProblem}`) }}</p>
      </div>
      <p v-if="precheck" class="file-hint precheck-note">{{ t('direct.precheckNote') }}</p>
      <p class="note">{{ purpose === 'check' ? t('halfcheck.sessionNote') : t('direct.note') }}</p>
      <van-checkbox v-model="share" shape="square" icon-size="18px" class="share" data-testid="share-with-support">{{ t('direct.shareWithSupport') }}</van-checkbox>
      <van-button block round type="primary" size="large" native-type="submit" :disabled="!ready">{{ t('direct.continue') }}</van-button>
    </form>
  </van-popup>
</template>

<style scoped>
.sheet {
  padding: 20px 16px 16px;
}
.sheet h2 {
  margin: 0 0 8px;
  font-size: 18px;
}
.lead {
  margin: 0 0 12px;
  font-size: 14px;
  line-height: 1.6;
  color: var(--c-text-2);
}
.phone-note {
  margin: 0 0 12px;
  padding: 10px 12px;
  border-radius: 10px;
  background: var(--c-warn-soft);
  color: var(--c-warn-ink);
  font-size: 14px;
  line-height: 1.6;
}
.how {
  margin: 0 0 16px;
  padding-left: 20px;
  list-style: decimal;
  font-size: 14px;
  line-height: 1.6;
  color: var(--c-text-2);
}
.label {
  display: block;
  margin-bottom: 6px;
  font-size: 13px;
  font-weight: 600;
  color: var(--c-text-2);
}
.area {
  display: block;
  width: 100%;
  box-sizing: border-box;
  min-height: 120px;
  padding: 12px;
  border: 1px solid var(--c-fill-strong);
  border-radius: 10px;
  background: var(--c-fill);
  color: inherit;
  font: 13px/1.5 ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  word-break: break-all;
  resize: vertical;
}
.drop {
  border-radius: 10px;
}
.drop.over {
  outline: 2px dashed var(--c-link);
  outline-offset: 2px;
}
.file-row {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-top: 10px;
}
.pick {
  flex: none;
  min-height: 44px;
  padding: 0 16px;
}
.file-hint {
  margin: 0;
  font-size: 12px;
  line-height: 1.5;
  color: var(--c-text-2);
}
.picker {
  position: absolute;
  width: 1px;
  height: 1px;
  padding: 0;
  border: 0;
  clip-path: inset(50%);
  overflow: hidden;
}
.file-bad {
  margin: 8px 0 0;
  font-size: 13px;
  line-height: 1.5;
  color: var(--c-danger);
}
.from-file {
  margin: 0 0 8px;
  font-size: 12px;
  line-height: 1.5;
  color: var(--c-text-2);
  word-break: break-all;
}
.held {
  padding: 12px;
  border: 1px solid var(--c-fill-strong);
  border-radius: 10px;
  background: var(--c-fill);
}
.held.bad {
  border-color: var(--c-danger);
}
.held-title {
  margin: 0 0 8px;
  font-size: 14px;
  font-weight: 600;
  line-height: 1.5;
}
.held-facts {
  margin: 0 0 10px;
  font-size: 13px;
}
.held-facts > div {
  display: flex;
  justify-content: space-between;
  gap: 12px;
  padding: 4px 0;
}
.held-facts dt {
  color: var(--c-text-2);
}
.held-facts dd {
  margin: 0;
  font-weight: 600;
  text-align: end;
  word-break: break-all;
}
.precheck {
  display: flex;
  align-items: center;
  gap: 6px;
  margin: 0 0 10px;
  font-size: 13px;
  color: var(--c-text-2);
}
.precheck-note {
  margin-top: 12px;
}
.again {
  min-height: 44px;
  padding: 0 16px;
}
.note {
  margin: 12px 0 16px;
  padding: 10px 12px;
  border: 1px solid var(--c-note-line);
  border-radius: 8px;
  background: var(--c-note-bg);
  font-size: 13px;
  line-height: 1.5;
}
.share {
  margin: 0 0 12px;
  min-height: 44px;
  font-size: 13px;
  line-height: 1.5;
}
.open-session {
  display: flex;
  flex-direction: column;
  justify-content: center;
  gap: 2px;
  min-height: 44px;
  margin: 8px 0 4px;
  padding: 8px 12px;
  border: 1px solid var(--c-link);
  border-radius: 10px;
  color: var(--c-link);
  font-weight: 600;
  text-decoration: none;
  word-break: break-all;
}
.open-session .url {
  font-weight: 400;
  font-size: 12px;
  opacity: 0.85;
}
</style>
