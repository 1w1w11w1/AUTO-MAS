// 仅保存本客户端的展示顺序，暂时不可用的托管保留原来的位置。
const key = 'auto-mas.scriptOrder'

export interface DisplayOrderResult<T> {
  items: T[]
  corrupted: boolean
}

function readOrder(): { ids: string[]; corrupted: boolean } {
  let raw: string | null
  try {
    raw = localStorage.getItem(key)
  } catch {
    return { ids: [], corrupted: true }
  }
  if (!raw) return { ids: [], corrupted: false }
  try {
    const ids: unknown = JSON.parse(raw)
    if (!Array.isArray(ids) || !ids.every(id => typeof id === 'string')) {
      return { ids: [], corrupted: true }
    }
    return { ids, corrupted: false }
  } catch {
    return { ids: [], corrupted: true }
  }
}

export function applyDisplayOrder<T extends { id: string }>(items: T[]): DisplayOrderResult<T> {
  const { ids, corrupted } = readOrder()
  if (corrupted || ids.length === 0) {
    return { items: [...items], corrupted }
  }
  const remaining = new Map(items.map(item => [item.id, item]))
  const ordered: T[] = []
  for (const id of ids) {
    const item = remaining.get(id)
    if (item) {
      ordered.push(item)
      remaining.delete(id)
    }
  }
  return { items: ordered.concat([...remaining.values()]), corrupted: false }
}

export function inDisplayOrder<T extends { id: string }>(items: T[]): T[] {
  return applyDisplayOrder(items).items
}

export function saveDisplayOrder(ids: string[]) {
  const { ids: current, corrupted } = readOrder()
  if (corrupted) {
    localStorage.setItem(key, JSON.stringify(ids))
    return
  }
  const visible = new Set(ids)
  let next = 0
  const order = current.map(id => (visible.has(id) ? ids[next++] : id))
  localStorage.setItem(key, JSON.stringify(order.concat(ids.slice(next))))
}

export function resetDisplayOrder() {
  localStorage.removeItem(key)
}
