// 仅保存本客户端的展示顺序，暂时不可用的托管保留原来的位置。
const key = 'auto-mas.scriptOrder'

function readOrder(): string[] {
  const raw = localStorage.getItem(key)
  if (!raw) return []
  const ids: unknown = JSON.parse(raw)
  if (!Array.isArray(ids) || !ids.every(id => typeof id === 'string')) {
    throw new Error('托管排序数据无效')
  }
  return ids
}

export function inDisplayOrder<T extends { id: string }>(items: T[]): T[] {
  const remaining = new Map(items.map(item => [item.id, item]))
  const ordered: T[] = []
  for (const id of readOrder()) {
    const item = remaining.get(id)
    if (item) {
      ordered.push(item)
      remaining.delete(id)
    }
  }
  return ordered.concat([...remaining.values()])
}

export function saveDisplayOrder(ids: string[]) {
  const visible = new Set(ids)
  let next = 0
  const order = readOrder().map(id => (visible.has(id) ? ids[next++] : id))
  localStorage.setItem(key, JSON.stringify(order.concat(ids.slice(next))))
}
