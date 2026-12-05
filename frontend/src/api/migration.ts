/** 溯源版本核验单 / 旧清单迁移接口封装。 */
import { fetchJson, postJson, request } from './client'

export type JsonRecord = Record<string, any>

export function getMigrationState(): Promise<JsonRecord> {
  return fetchJson('/api/migration/state')
}

export function getVerificationSheet(shipmentId?: string): Promise<JsonRecord> {
  const query = shipmentId ? `?shipment_id=${encodeURIComponent(shipmentId)}` : ''
  return fetchJson(`/api/migration/verification-sheet${query}`)
}

export function getSheetByNo(sheetNo: string): Promise<JsonRecord> {
  return fetchJson(`/api/migration/sheets/${encodeURIComponent(sheetNo)}`)
}

export function createConversion(payload: JsonRecord): Promise<JsonRecord> {
  return postJson('/api/migration/conversions', payload)
}

export function rollbackConversion(conversionId: string, reason = ''): Promise<JsonRecord> {
  return postJson(`/api/migration/conversions/${encodeURIComponent(conversionId)}/rollback`, {
    rolled_back_by: '库管-陈大伟',
    reason,
  })
}

export function ingestManifestJson(payload: JsonRecord): Promise<JsonRecord> {
  return postJson('/api/migration/manifests', payload)
}

export async function ingestManifestText(
  text: string,
  contentType: 'text/csv' | 'application/json',
  shipmentId?: string,
  format?: 'old' | 'new',
): Promise<JsonRecord> {
  const params = new URLSearchParams()
  if (shipmentId) params.set('shipment_id', shipmentId)
  if (format) params.set('format', format)
  const query = params.toString() ? `?${params.toString()}` : ''
  const response = await request(`/api/migration/manifests${query}`, {
    method: 'POST',
    headers: { 'Content-Type': `${contentType}; charset=utf-8` },
    body: text,
  })
  if (!response.ok) {
    const body = await response.json().catch(() => ({ detail: '清单提交失败' }))
    throw new Error(body.detail || `接口返回 ${response.status}`)
  }
  return (await response.json()) as JsonRecord
}

export async function uploadManifestFile(file: File, shipmentId?: string): Promise<JsonRecord> {
  const form = new FormData()
  form.append('file', file)
  if (shipmentId) form.append('shipment_id', shipmentId)
  const response = await fetch('/api/migration/manifests', { method: 'POST', body: form })
  if (!response.ok) {
    const body = await response.json().catch(() => ({ detail: '文件上传失败' }))
    throw new Error(body.detail || `接口返回 ${response.status}`)
  }
  return (await response.json()) as JsonRecord
}

export function getReceipt(receiptNo: string): Promise<JsonRecord> {
  return fetchJson(`/api/migration/receipts/${encodeURIComponent(receiptNo)}`)
}

export function postSignoff(payload: JsonRecord): Promise<JsonRecord> {
  return postJson('/api/migration/sign', payload)
}
