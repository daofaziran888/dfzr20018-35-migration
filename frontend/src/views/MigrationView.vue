<template>
  <div class="migration-page">
    <div class="page-head">
      <div>
        <h2>溯源版本核验单 · 旧清单迁移</h2>
        <p class="page-desc">
          旧客户端按原列名交换清单（清单版本 V1），新客户端依赖文件版次 V2 并核对码、实际发运箱与检测报告。
          发运端以溯源版本核验单确认实际签领，旧新重提只认一次，撤回转换不抹已办记录。
        </p>
      </div>
      <div class="page-actions">
        <button class="btn" :disabled="loadingState" @click="refreshState">刷新状态</button>
        <button class="btn primary" @click="loadDemoSheet">查看预置演示核验单</button>
      </div>
    </div>

    <div class="stat-row" v-if="state">
      <div class="stat-card"><span class="stat-label">迁移清单</span><span class="stat-value">{{ state.counts.manifests }}</span></div>
      <div class="stat-card"><span class="stat-label">清单行</span><span class="stat-value">{{ state.counts.lines }}</span></div>
      <div class="stat-card"><span class="stat-label">发运端签领</span><span class="stat-value">{{ state.counts.signoffs }}</span></div>
      <div class="stat-card"><span class="stat-label">版次切换单</span><span class="stat-value">{{ state.counts.conversions }}</span></div>
      <div class="stat-card"><span class="stat-label">回执</span><span class="stat-value">{{ state.counts.receipts }}</span></div>
      <div class="stat-card"><span class="stat-label">核验单</span><span class="stat-value">{{ state.counts.sheets }}</span></div>
    </div>

    <div class="mig-grid">
      <!-- 左列：版次切换 + 转换单 -->
      <section class="panel">
        <h3>① 新格式切换（库管）</h3>
        <p class="panel-hint">切换后旧版清单仍可按原列名提交读取；切换单可撤回，已办签领保留。</p>
        <div class="form-row">
          <label class="field">
            <span>发运范围（发运批次/核验范围号）</span>
            <input v-model="shipmentId" placeholder="如 SHIP-MIG-20261205" />
          </label>
          <label class="field narrow">
            <span>操作人</span>
            <input v-model="operator" />
          </label>
        </div>
        <button class="btn primary" :disabled="switching || !shipmentId" @click="doSwitch">
          {{ switching ? '切换中…' : '切换到新格式版次 V2' }}
        </button>
        <p v-if="switchError" class="error-text">{{ switchError }}</p>

        <div class="table-scroll" style="margin-top:12px">
          <table class="data-table">
            <thead>
              <tr><th>转换单号</th><th>范围</th><th>版次</th><th>状态</th><th>切换时间</th><th>操作</th></tr>
            </thead>
            <tbody>
              <tr v-for="c in state?.conversions ?? []" :key="c.conversion_id">
                <td>{{ c.conversion_id }}</td>
                <td>{{ c.shipment_id || '全局' }}</td>
                <td>{{ c.from_edition }} → {{ c.to_edition }}</td>
                <td>
                  <span class="badge" :class="c.status === '已启用' ? 'ok' : 'muted'">{{ c.status }}</span>
                </td>
                <td>{{ c.switched_at }}</td>
                <td class="row-actions">
                  <button v-if="c.status === '已启用'" class="link danger" :disabled="busyId === c.conversion_id"
                          @click="doRollback(c)">撤回转换</button>
                  <span v-else class="muted-text">{{ c.rollback_at || '已撤回' }}</span>
                </td>
              </tr>
              <tr v-if="!state?.conversions?.length"><td colspan="6" class="empty-state">暂无转换单</td></tr>
            </tbody>
          </table>
        </div>
      </section>

      <!-- 右列：清单提交 -->
      <section class="panel">
        <h3>② 提交迁移清单（车队旧单 / 库管新单）</h3>
        <div class="form-row">
          <label class="field">
            <span>内容方式</span>
            <select v-model="mode">
              <option value="csv">CSV 旧清单（原列名）</option>
              <option value="json">JSON（旧/新格式）</option>
              <option value="file">上传文件</option>
            </select>
          </label>
          <label class="field narrow">
            <span>格式判定</span>
            <select v-model="formatHint">
              <option value="auto">自动识别版次</option>
              <option value="old">强制旧格式 V1</option>
              <option value="new">强制新格式 V2</option>
            </select>
          </label>
        </div>

        <template v-if="mode === 'file'">
          <input type="file" accept=".csv,.json,text/csv,application/json" @change="onFileChange" />
          <p class="panel-hint" v-if="file">已选择：{{ file.name }}（{{ (file.size / 1024).toFixed(1) }} KB）</p>
        </template>
        <template v-else>
          <textarea v-model="text" class="manifest-text" :placeholder="mode === 'csv' ? csvSample : jsonSample"
                    rows="9"></textarea>
        </template>

        <div class="actions">
          <button class="btn primary" :disabled="submitting || !canSubmit" @click="doSubmit">
            {{ submitting ? '核验中…' : '提交并出具回执' }}
          </button>
          <button class="btn ghost" @click="fillSample">填入示例</button>
        </div>
        <p v-if="submitError" class="error-text">{{ submitError }}</p>

        <div v-if="ingestResult" class="receipt-box">
          <div class="receipt-title">
            回执 {{ ingestResult.receipt_no }}
            <span class="badge" :class="ingestResult.format === 'new' ? 'new' : 'old'">
              采用版次 {{ ingestResult.adopted_edition }}（{{ ingestResult.format === 'new' ? '新格式' : '旧格式原列名' }}）
            </span>
          </div>
          <p class="receipt-msg">{{ ingestResult.receipt?.message }}</p>
          <div class="receipt-three">
            <div class="receipt-col">
              <strong>能继续的箱（{{ ingestResult.continuable_boxes?.length ?? 0 }}）</strong>
              <div class="chips">
                <span v-for="b in ingestResult.continuable_boxes" :key="b" class="chip ok">{{ b }}</span>
                <span v-if="!ingestResult.continuable_boxes?.length" class="muted-text">无</span>
              </div>
            </div>
            <div class="receipt-col">
              <strong>需要补核的码（{{ ingestResult.codes_to_recheck?.length ?? 0 }}）</strong>
              <div class="chips">
                <span v-for="c in ingestResult.codes_to_recheck" :key="c" class="chip warn">{{ c }}</span>
                <span v-if="!ingestResult.codes_to_recheck?.length" class="muted-text">无</span>
              </div>
            </div>
            <div class="receipt-col">
              <strong>签领认录（{{ ingestResult.counts?.signed ?? 0 }}）</strong>
              <div class="chips">
                <span v-for="s in ingestResult.receipt?.sign_receipts ?? []" :key="s.signoff_id"
                      class="chip" :class="s.duplicate ? 'dup' : 'ok'">
                  {{ s.box_no }} · {{ s.signer }}<template v-if="s.duplicate">（重提去重）</template>
                </span>
                <span v-if="!(ingestResult.receipt?.sign_receipts?.length)" class="muted-text">本单无签领行</span>
              </div>
            </div>
          </div>
          <details class="raw-details">
            <summary>查看逐箱核验明细（{{ ingestResult.lines?.length ?? 0 }} 行）</summary>
            <div class="table-scroll">
              <table class="data-table">
                <thead><tr><th>箱号</th><th>码文本</th><th>批次</th><th>签领时间</th><th>结论</th><th>原因</th></tr></thead>
                <tbody>
                  <tr v-for="l in ingestResult.lines" :key="l.line_id">
                    <td>{{ l.box_no || '—' }}</td>
                    <td>{{ l.code_text || '—' }}</td>
                    <td>{{ l.resolved_batch || l.batch_raw || '—' }}</td>
                    <td>{{ l.sign_time || '—' }}</td>
                    <td><span class="badge" :class="stateBadge(l.state)">{{ l.state_label }}</span></td>
                    <td class="reason-cell">
                      <span v-for="r in l.reasons.filter((x: any) => x.blocking)" :key="r.code" class="reason">{{ r.label }}</span>
                      <span v-if="!l.reasons.some((x: any) => x.blocking)" class="muted-text">核对通过</span>
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
          </details>
        </div>
      </section>
    </div>

    <!-- ③ 溯源版本核验单 -->
    <section class="panel sheet-panel">
      <div class="sheet-head">
        <h3>③ 溯源版本核验单（出库发运确认实际签领）</h3>
        <div class="actions">
          <label class="inline-field">范围
            <input v-model="sheetShipment" placeholder="发运批次号，留空为全部" />
          </label>
          <button class="btn primary" :disabled="sheetLoading" @click="loadSheet">
            {{ sheetLoading ? '生成中…' : '生成/刷新核验单' }}
          </button>
        </div>
      </div>
      <p v-if="sheetError" class="error-text">{{ sheetError }}</p>

      <template v-if="sheet">
        <div class="sheet-meta">
          <span>核验单号：<b>{{ sheet.sheet_no }}</b></span>
          <span>生成时间：{{ sheet.generated_at }}</span>
          <span>采用版次：<b>{{ sheet.adopted_edition }}</b></span>
          <span v-if="sheet.conversion">
            切换单：{{ sheet.conversion.conversion_id }}
            <span class="badge" :class="sheet.conversion.status === '已启用' ? 'ok' : 'muted'">{{ sheet.conversion.status }}</span>
          </span>
        </div>
        <div class="stat-row">
          <div class="stat-card"><span class="stat-label">清单/行</span><span class="stat-value">{{ sheet.summary.manifest_count }} / {{ sheet.summary.line_count }}</span></div>
          <div class="stat-card"><span class="stat-label">已实际签领</span><span class="stat-value good">{{ sheet.summary.signed_count }}</span></div>
          <div class="stat-card"><span class="stat-label">能继续的箱</span><span class="stat-value good">{{ sheet.summary.continuable_box_count }}</span></div>
          <div class="stat-card"><span class="stat-label">仍待核/留箱</span><span class="stat-value warn">{{ sheet.summary.pending_count }}（箱 {{ sheet.summary.held_box_count }}）</span></div>
          <div class="stat-card"><span class="stat-label">需补核的码</span><span class="stat-value warn">{{ sheet.summary.recheck_code_count }}</span></div>
          <div class="stat-card"><span class="stat-label">旧新重提去重</span><span class="stat-value">{{ sheet.summary.duplicate_signoff_count }}</span></div>
        </div>

        <div class="tabs">
          <button v-for="t in tabs" :key="t.key" class="tab" :class="{ active: activeTab === t.key }" @click="activeTab = t.key">
            {{ t.label }} <em>{{ tabCount(t.key) }}</em>
          </button>
        </div>

        <div v-if="activeTab === 'signed'" class="table-scroll">
          <table class="data-table">
            <thead><tr><th>箱号</th><th>溯源码文本</th><th>货物</th><th>签领人</th><th>签领时间（原单保留）</th><th>来源版次</th><th>重提</th><th>原清单内容</th></tr></thead>
            <tbody>
              <tr v-for="s in sheet.signed" :key="s.signoff_id">
                <td>{{ s.box_no }}</td><td>{{ s.code_text }}</td><td>{{ s.goods_name || '—' }}</td>
                <td>{{ s.signer || '—' }}</td><td class="nowrap">{{ s.sign_time }}</td>
                <td>{{ s.edition || s.source_format || '—' }}</td>
                <td>
                  <span v-if="s.resubmit_count" class="badge dup">重提 {{ s.resubmit_count }} 次已去重</span>
                  <span v-else class="muted-text">首次认录</span>
                </td>
                <td>
                  <details class="raw-details">
                    <summary>原始列</summary>
                    <pre class="json-pre">{{ JSON.stringify(s.original_row, null, 2) }}</pre>
                  </details>
                </td>
              </tr>
              <tr v-if="!sheet.signed.length"><td colspan="8" class="empty-state">该范围暂无实际签领记录</td></tr>
            </tbody>
          </table>
        </div>

        <div v-else-if="activeTab === 'continue'" class="table-scroll">
          <table class="data-table">
            <thead><tr><th>箱号</th><th>码</th><th>批次</th><th>检测报告</th><th>核对结论</th></tr></thead>
            <tbody>
              <tr v-for="l in sheet.continuable_items" :key="l.line_id">
                <td>{{ l.box_no }}</td><td>{{ l.code_text }}</td><td>{{ l.resolved_batch || l.batch_raw }}</td>
                <td>{{ l.report_ref || '—' }}</td>
                <td><span class="badge ok">三方一致，可继续</span></td>
              </tr>
              <tr v-if="!sheet.continuable_items.length"><td colspan="5" class="empty-state">暂无可以继续的箱</td></tr>
            </tbody>
          </table>
        </div>

        <div v-else-if="activeTab === 'pending'" class="table-scroll">
          <table class="data-table">
            <thead><tr><th>箱号</th><th>码文本</th><th>清单批次</th><th>结论</th><th>待核原因</th></tr></thead>
            <tbody>
              <tr v-for="l in sheet.pending" :key="l.line_id" :class="{ 'row-held': l.box_held }">
                <td>{{ l.box_no || '—' }}</td><td>{{ l.code_text || '—' }}</td>
                <td>{{ l.batch_raw || '（空）' }}</td>
                <td><span class="badge" :class="stateBadge(l.state)">{{ l.state_label }}</span></td>
                <td class="reason-cell">
                  <span v-for="r in l.reasons" :key="r.code" class="reason" :class="{ blocking: r.blocking }">{{ r.label }}</span>
                </td>
              </tr>
              <tr v-if="!sheet.pending.length"><td colspan="5" class="empty-state">没有待核货物</td></tr>
            </tbody>
          </table>
        </div>

        <div v-else class="code-list">
          <div v-for="c in sheet.code_items" :key="c.code_text" class="code-card">
            <div class="code-head">
              <span class="chip warn">{{ c.code_text }}</span>
              <span class="muted-text">出现 {{ c.occurrences.length }} 次 · 需补核</span>
            </div>
            <ul class="reason-list">
              <li v-for="r in c.reasons" :key="r.code">{{ r.label }}</li>
            </ul>
            <table class="data-table">
              <thead><tr><th>箱号</th><th>批次</th><th>行状态</th><th>清单</th></tr></thead>
              <tbody>
                <tr v-for="(o, i) in c.occurrences" :key="i">
                  <td>{{ o.box_no || '—' }}</td><td>{{ o.batch || '（缺失）' }}</td>
                  <td>{{ o.state }}</td><td>{{ o.manifest_id }} #{{ o.line_no }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <p v-if="!sheet.code_items.length" class="empty-state">没有需要补核的码</p>
        </div>
      </template>
      <p v-else-if="!sheetLoading" class="empty-state">选择发运范围后生成核验单；也可直接查看预置演示单。</p>
    </section>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import {
  createConversion, getMigrationState, getSheetByNo, getVerificationSheet,
  ingestManifestJson, ingestManifestText, rollbackConversion, uploadManifestFile,
} from '@/api/migration'

const state = ref<any>(null)
const loadingState = ref(false)
const shipmentId = ref('SHIP-MIG-20261205')
const sheetShipment = ref('SHIP-MIG-20261205')
const operator = ref('库管-陈大伟')
const switching = ref(false)
const switchError = ref('')
const busyId = ref('')

const mode = ref<'csv' | 'json' | 'file'>('csv')
const formatHint = ref<'auto' | 'old' | 'new'>('auto')
const text = ref('')
const file = ref<File | null>(null)
const submitting = ref(false)
const submitError = ref('')
const ingestResult = ref<any>(null)

const sheet = ref<any>(null)
const sheetLoading = ref(false)
const sheetError = ref('')
const activeTab = ref('signed')

const csvSample = `序号,旧溯源码,箱号,药材名称,批次号,承运车辆,签领人,签领时间,数量
1,OLD-DEMO-01,BOX-DEMO-1,党参片,WARE-001,甘E·D1205,马建国,2026-12-05 09:12:00,40
2,OLD-DEMO-DUP,BOX-DEMO-2,党参片,WARE-001,甘E·D1205,马建国,2026-12-05 09:15:00,30
3,OLD-DEMO-DUP,BOX-DEMO-3,黄芪段,WARE-002,,,,25
4,OLD-DEMO-MISS,BOX-DEMO-4,,,,,,10`

const jsonSample = JSON.stringify({
  清单版本: 'V1',
  shipment_id: 'SHIP-EXAMPLE',
  rows: [
    { 旧溯源码: 'OLD-J-1', 箱号: 'BOX-J1', 药材名称: '党参片', 批次号: 'WARE-001', 签领人: '马建国', 签领时间: '2026-12-05 09:00:00' },
  ],
}, null, 2)

const tabs = [
  { key: 'signed', label: '已实际签领' },
  { key: 'continue', label: '能继续的箱' },
  { key: 'pending', label: '仍待核/留箱' },
  { key: 'codes', label: '需要补核的码' },
]

const canSubmit = computed(() => {
  if (mode.value === 'file') return !!file.value
  return text.value.trim().length > 0
})

function stateBadge(s: string) {
  if (s === 'signed') return 'ok'
  if (s === 'continuable') return 'ok'
  if (s === 'held') return 'warn'
  return 'muted'
}

function tabCount(key: string) {
  if (!sheet.value) return 0
  if (key === 'signed') return sheet.value.signed?.length ?? 0
  if (key === 'continue') return sheet.value.continuable_items?.length ?? 0
  if (key === 'pending') return sheet.value.pending?.length ?? 0
  return sheet.value.code_items?.length ?? 0
}

async function refreshState() {
  loadingState.value = true
  try {
    state.value = await getMigrationState()
  } catch (e: any) {
    switchError.value = e?.message ?? '状态加载失败'
  } finally {
    loadingState.value = false
  }
}

function fillSample() {
  text.value = mode.value === 'json' ? jsonSample : csvSample
}

function onFileChange(event: Event) {
  const target = event.target as HTMLInputElement
  file.value = target.files?.[0] ?? null
}

async function doSwitch() {
  switching.value = true
  switchError.value = ''
  try {
    const result = await createConversion({
      shipment_id: shipmentId.value.trim(),
      to_edition: 'V2',
      switched_by: operator.value.trim() || '库管',
    })
    ingestResult.value = result.receipt ? { ...result, lines: [] } : ingestResult.value
    await refreshState()
    await loadSheet()
  } catch (e: any) {
    switchError.value = e?.message ?? '切换失败'
  } finally {
    switching.value = false
  }
}

async function doRollback(c: any) {
  if (!window.confirm(`确认撤回转换单 ${c.conversion_id}？清单、核验行与已办签领记录都会保留。`)) return
  busyId.value = c.conversion_id
  try {
    await rollbackConversion(c.conversion_id, '页面操作撤回')
    await refreshState()
    await loadSheet()
  } catch (e: any) {
    window.alert(e?.message ?? '撤回失败')
  } finally {
    busyId.value = ''
  }
}

async function doSubmit() {
  submitting.value = true
  submitError.value = ''
  try {
    const scope = shipmentId.value.trim() || undefined
    if (mode.value === 'file' && file.value) {
      ingestResult.value = await uploadManifestFile(file.value, scope)
    } else if (mode.value === 'json') {
      let payload: any
      try {
        payload = JSON.parse(text.value)
      } catch {
        throw new Error('JSON 内容无法解析，请检查格式')
      }
      if (scope && typeof payload === 'object' && !Array.isArray(payload) && !payload.shipment_id) {
        payload.shipment_id = scope
      }
      if (formatHint.value !== 'auto' && typeof payload === 'object' && !Array.isArray(payload)) {
        payload.format = formatHint.value
      }
      ingestResult.value = await ingestManifestJson(payload)
    } else {
      ingestResult.value = await ingestManifestText(
        text.value, 'text/csv', scope,
        formatHint.value === 'auto' ? undefined : formatHint.value,
      )
    }
    await refreshState()
    sheetShipment.value = ingestResult.value?.shipment_id || sheetShipment.value
    await loadSheet()
  } catch (e: any) {
    submitError.value = e?.message ?? '提交失败'
  } finally {
    submitting.value = false
  }
}

async function loadSheet() {
  sheetLoading.value = true
  sheetError.value = ''
  try {
    sheet.value = await getVerificationSheet(sheetShipment.value.trim() || undefined)
  } catch (e: any) {
    sheetError.value = e?.message ?? '核验单生成失败'
  } finally {
    sheetLoading.value = false
  }
}

async function loadDemoSheet() {
  sheetLoading.value = true
  sheetError.value = ''
  try {
    sheet.value = await getSheetByNo('TVV-DEMO-20261205-01')
    sheetShipment.value = 'SHIP-MIG-20261205'
    activeTab.value = 'signed'
  } catch (e: any) {
    sheetError.value = e?.message ?? '演示核验单不存在，请先重启后端播种'
  } finally {
    sheetLoading.value = false
  }
}

onMounted(() => {
  fillSample()
  refreshState()
  loadSheet()
})
</script>

<style scoped>
.mig-grid {
  display: grid;
  grid-template-columns: minmax(360px, 0.9fr) minmax(420px, 1.1fr);
  gap: 16px;
  margin: 16px 0;
}
@media (max-width: 1100px) {
  .mig-grid { grid-template-columns: 1fr; }
}
.panel {
  background: #fff;
  border: 1px solid var(--border);
  border-radius: 12px;
  padding: 16px 18px;
}
.panel h3, .sheet-panel h3 { margin: 0 0 6px; font-size: 17px; }
.panel-hint { color: var(--muted); font-size: 12.5px; margin: 0 0 12px; line-height: 1.6; }
.form-row { display: flex; gap: 12px; flex-wrap: wrap; margin-bottom: 12px; }
.field { display: flex; flex-direction: column; gap: 4px; font-size: 12px; color: var(--muted); flex: 1; min-width: 180px; }
.field.narrow { flex: 0 0 140px; }
.field input, .field select, .inline-field input {
  font: inherit; border: 1px solid #9eafa4; border-radius: 6px; padding: 8px; background: #fff; color: #192e27;
}
.inline-field { display: flex; align-items: center; gap: 6px; font-size: 12px; color: var(--muted); }
.inline-field input { width: 220px; }
.manifest-text {
  width: 100%; box-sizing: border-box; border: 1px solid #9eafa4; border-radius: 8px;
  padding: 10px; font-family: 'IBM Plex Mono', Menlo, monospace; font-size: 12.5px; line-height: 1.55;
  resize: vertical; background: #fbfdfc;
}
.actions { display: flex; gap: 10px; align-items: center; margin-top: 10px; flex-wrap: wrap; }
.badge { display: inline-block; padding: 2px 9px; border-radius: 999px; font-size: 12px; font-style: normal; white-space: nowrap; }
.badge.ok { background: #e3f2e1; color: #1d6b32; }
.badge.warn { background: #fdeeda; color: #9a5b06; }
.badge.muted { background: #eef1ef; color: #50665e; }
.badge.old { background: #e7eefc; color: #1f4fb0; }
.badge.new { background: #e3f2e1; color: #1d6b32; }
.badge.dup { background: #f3e8fd; color: #6b21a8; }
.link.danger { color: #b42318; }
.muted-text { color: var(--muted); font-size: 12.5px; }
.nowrap { white-space: nowrap; }
.receipt-box { margin-top: 14px; border: 1px solid #bcd3c4; border-radius: 10px; padding: 12px 14px; background: #f7fbf8; }
.receipt-title { font-weight: 700; font-size: 14px; display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }
.receipt-msg { font-size: 13px; color: #344e40; margin: 6px 0 10px; }
.receipt-three { display: grid; grid-template-columns: repeat(3, 1fr); gap: 10px; }
@media (max-width: 720px) { .receipt-three { grid-template-columns: 1fr; } }
.receipt-col { font-size: 12.5px; }
.chips { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 6px; }
.chip { display: inline-block; padding: 3px 10px; border-radius: 999px; background: #eef1ef; border: 1px solid var(--border); font-size: 12px; }
.chip.ok { background: #e3f2e1; border-color: #bfe0c2; color: #1d6b32; }
.chip.warn { background: #fdeeda; border-color: #f3d9b4; color: #9a5b06; }
.chip.dup { background: #f3e8fd; border-color: #e2cdf8; color: #6b21a8; }
.raw-details { margin-top: 10px; }
.raw-details summary { cursor: pointer; font-size: 12.5px; color: var(--brand); }
.json-pre { background: #1e293b; color: #d7e3dc; border-radius: 8px; padding: 10px; font-size: 11.5px; overflow-x: auto; max-height: 260px; }
.reason-cell { max-width: 360px; }
.reason { display: inline-block; font-size: 12px; color: #50665e; background: #f1f4f2; border-radius: 4px; padding: 1px 7px; margin: 2px 4px 2px 0; }
.reason.blocking { background: #fdeceb; color: #b42318; }
.sheet-panel { margin-bottom: 32px; }
.sheet-head { display: flex; justify-content: space-between; align-items: flex-end; gap: 12px; flex-wrap: wrap; }
.sheet-meta { display: flex; flex-wrap: wrap; gap: 18px; font-size: 13px; color: #344e40; margin: 10px 0 4px; }
.stat-value.good { color: #1d6b32; }
.stat-value.warn { color: #9a5b06; }
.tabs { display: flex; gap: 6px; flex-wrap: wrap; margin: 14px 0 10px; border-bottom: 1px solid var(--border); }
.tab { border: none; background: transparent; padding: 8px 14px; font-size: 13.5px; cursor: pointer; color: var(--muted); border-bottom: 2px solid transparent; }
.tab.active { color: #163e32; font-weight: 700; border-bottom-color: #175849; }
.tab em { font-style: normal; background: #e6ede7; border-radius: 999px; padding: 0 8px; font-size: 11.5px; margin-left: 4px; }
tr.row-held { background: #fff8f6; }
.code-list { display: flex; flex-direction: column; gap: 12px; }
.code-card { border: 1px solid var(--border); border-radius: 10px; padding: 12px; background: #fcfdfc; }
.code-head { display: flex; align-items: center; gap: 10px; margin-bottom: 8px; }
.reason-list { margin: 0 0 10px; padding-left: 18px; font-size: 12.5px; color: #9a5b06; line-height: 1.7; }
.page-actions { display: flex; gap: 8px; }
</style>
