import { beforeEach, describe, expect, it, vi } from 'vitest'
import {
  applyDisplayOrder,
  inDisplayOrder,
  resetDisplayOrder,
  saveDisplayOrder,
} from './scriptOrder'

const STORAGE_KEY = 'auto-mas.scriptOrder'

function createMemoryStorage() {
  const store = new Map<string, string>()
  return {
    getItem: (key: string) => store.get(key) ?? null,
    setItem: (key: string, value: string) => {
      store.set(key, value)
    },
    removeItem: (key: string) => {
      store.delete(key)
    },
    clear: () => {
      store.clear()
    },
  }
}

describe('scriptOrder', () => {
  beforeEach(() => {
    vi.stubGlobal('localStorage', createMemoryStorage())
  })

  it('orders items according to saved local order and keeps unknown trailing items', () => {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(['b', 'hidden', 'a']))
    const result = applyDisplayOrder([{ id: 'a' }, { id: 'b' }, { id: 'c' }])
    expect(result).toEqual({
      items: [{ id: 'b' }, { id: 'a' }, { id: 'c' }],
      corrupted: false,
    })
  })

  it.each(['{invalid-json', JSON.stringify({ ids: ['a'] }), JSON.stringify(['a', 123])])(
    'falls back to backend order without throwing when localStorage is corrupted (%s)',
    raw => {
      localStorage.setItem(STORAGE_KEY, raw)
      const backend = [{ id: 'first' }, { id: 'second' }]
      const result = applyDisplayOrder(backend)
      expect(result).toEqual({ items: backend, corrupted: true })
      expect(inDisplayOrder(backend)).toEqual(backend)
    }
  )

  it('recovers via resetDisplayOrder and saveDisplayOrder after corruption', () => {
    localStorage.setItem(STORAGE_KEY, 'not-json')
    resetDisplayOrder()
    expect(localStorage.getItem(STORAGE_KEY)).toBeNull()
    expect(applyDisplayOrder([{ id: 'x' }, { id: 'y' }])).toEqual({
      items: [{ id: 'x' }, { id: 'y' }],
      corrupted: false,
    })

    localStorage.setItem(STORAGE_KEY, '123')
    saveDisplayOrder(['y', 'x'])
    expect(applyDisplayOrder([{ id: 'x' }, { id: 'y' }])).toEqual({
      items: [{ id: 'y' }, { id: 'x' }],
      corrupted: false,
    })
  })
})
