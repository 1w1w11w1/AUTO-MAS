import * as fs from 'fs'
import * as path from 'path'
import { parse } from 'yaml'

import { getLogger } from './logger'

const logger = getLogger('后端配置')

/** 将升级前的 MAS 文档转成新结构，供首次启动时读取。 */
function legacyDocument(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(legacyDocument)
  if (typeof value !== 'object' || value === null) return value
  const record = value as Record<string, unknown>
  if (Array.isArray(record.instances)) {
    const order = record.instances as Array<{ uid: string; type: string }>
    return {
      order,
      data: Object.fromEntries(order.map(item => [item.uid, legacyDocument(record[item.uid])])),
    }
  }
  const result = Object.fromEntries(
    Object.entries(record)
      .filter(([key]) => key !== 'SubConfigsInfo')
      .map(([key, item]) => [key, legacyDocument(item)])
  )
  if (typeof record.SubConfigsInfo === 'object' && record.SubConfigsInfo !== null) {
    for (const [key, item] of Object.entries(record.SubConfigsInfo)) {
      result[key] = legacyDocument(item)
    }
  }
  return result
}

const RECORD_BUCKET_BY_YAML: Record<string, string> = {
  'scripts.yaml': 'scripts',
  'plans.yaml': 'plans',
  'games.yaml': 'games',
  'plugin_tools.yaml': 'tools',
}

/** 从一记录一文件目录（`<bucket>/<uid>.json` + `order.json`）只读组装 `{ order, data }`。 */
export function readRecordCollectionStrict(
  dataRoot: string,
  bucket: string
): { order: Array<{ uid: string; type: string }>; data: Record<string, unknown> } | undefined {
  const configDir = path.join(dataRoot, 'config')
  const colDir = path.join(configDir, bucket)
  if (!fs.existsSync(colDir) || !fs.statSync(colDir).isDirectory()) return undefined
  const onDisk = new Set(
    fs
      .readdirSync(colDir)
      .filter(name => name.endsWith('.json'))
      .map(name => name.slice(0, -5))
  )
  const orderPath = path.join(configDir, 'order.json')
  let storedOrder: string[] = []
  if (fs.existsSync(orderPath)) {
    const rawOrder: unknown = JSON.parse(fs.readFileSync(orderPath, 'utf8'))
    if (typeof rawOrder === 'object' && rawOrder !== null) {
      const list = (rawOrder as Record<string, unknown>)[bucket]
      if (Array.isArray(list)) storedOrder = list.map(item => String(item))
    }
  }
  const ordered = storedOrder.filter(uid => onDisk.has(uid))
  const seen = new Set(ordered)
  for (const uid of [...onDisk].sort()) {
    if (!seen.has(uid)) ordered.push(uid)
  }
  const order: Array<{ uid: string; type: string }> = []
  const data: Record<string, unknown> = {}
  for (const uid of ordered) {
    const raw: unknown = JSON.parse(fs.readFileSync(path.join(colDir, `${uid}.json`), 'utf8'))
    if (typeof raw !== 'object' || raw === null) throw new Error(`记录顶层必须为对象: ${bucket}/${uid}`)
    const rec = raw as Record<string, unknown>
    const recUid = typeof rec.uid === 'string' ? rec.uid : uid
    const recType = typeof rec.type_name === 'string' ? rec.type_name : ''
    order.push({ uid: recUid, type: recType })
    data[recUid] = typeof rec.data === 'object' && rec.data !== null ? rec.data : {}
  }
  return { order, data }
}

/** 单记录目录优先，其次 YAML；只有首次升级前允许读取旧 JSON。解析错误由调用方处理。 */
export function readBackendDocumentStrict(
  dataRoot: string,
  yamlName: string,
  legacyName?: string
): unknown {
  const bucket = RECORD_BUCKET_BY_YAML[yamlName]
  if (bucket) {
    const collection = readRecordCollectionStrict(dataRoot, bucket)
    if (collection !== undefined) return collection
  }
  const configDir = path.join(dataRoot, 'config')
  const yamlPath = path.join(configDir, yamlName)
  if (fs.existsSync(yamlPath)) return parse(fs.readFileSync(yamlPath, 'utf8')) as unknown
  if (!legacyName) return undefined
  const migrationPath = path.join(configDir, '.config-migration-v2.json')
  if (fs.existsSync(migrationPath)) {
    const migration: unknown = JSON.parse(fs.readFileSync(migrationPath, 'utf8'))
    if (
      typeof migration === 'object' &&
      migration !== null &&
      'complete' in migration &&
      migration.complete === true
    )
      return undefined
  }
  const legacyPath = path.join(configDir, legacyName)
  return fs.existsSync(legacyPath)
    ? legacyDocument(JSON.parse(fs.readFileSync(legacyPath, 'utf8')) as unknown)
    : undefined
}

export function readBackendDocument(
  dataRoot: string,
  yamlName: string,
  legacyName: string
): unknown {
  try {
    return readBackendDocumentStrict(dataRoot, yamlName, legacyName)
  } catch (error) {
    logger.warn(`读取后端配置失败: ${error instanceof Error ? error.message : String(error)}`)
    return undefined
  }
}
