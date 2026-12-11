import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { useLangStore } from '@/stores/lang'
import { AutoDeleteChatsCard } from '@/components/settings/AutoDeleteChatsCard'

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

let puts: unknown[]
let failPut = false

beforeEach(() => {
  puts = []
  failPut = false
  useLangStore.setState({ lang: 'en' })
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      const method = init?.method ?? 'GET'
      if (url.endsWith('/admin/api/runtime-settings') && method === 'PUT') {
        const body = JSON.parse(String(init?.body ?? '{}'))
        puts.push(body)
        if (failPut) return json({ detail: 'nope' }, 500)
        return json(body)
      }
      if (url.endsWith('/admin/api/runtime-settings')) {
        return json({ auto_delete_upstream_sessions: true })
      }
      return json({ detail: 'not mocked' }, 500)
    }),
  )
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

describe('auto-delete upstream chats setting', () => {
  it('loads on and persists both positions of the switch', async () => {
    render(<AutoDeleteChatsCard />)
    const toggle = await screen.findByRole('switch', {
      name: 'Auto-delete chats created by API requests',
    })
    await waitFor(() => expect(toggle.getAttribute('aria-checked')).toBe('true'))

    fireEvent.click(toggle)
    await waitFor(() => expect(puts).toEqual([{ auto_delete_upstream_sessions: false }]))
    await waitFor(() => expect(toggle.getAttribute('aria-checked')).toBe('false'))

    fireEvent.click(toggle)
    await waitFor(() =>
      expect(puts[1]).toEqual({ auto_delete_upstream_sessions: true }),
    )
    await waitFor(() => expect(toggle.getAttribute('aria-checked')).toBe('true'))

    act(() => useLangStore.getState().setLang('zh'))
    expect(screen.getByRole('switch', { name: '自动删除 API 创建的聊天' })).toBeTruthy()
    expect(screen.getByText('上游会话')).toBeTruthy()
  })

  it('rolls the switch back when the save fails', async () => {
    render(<AutoDeleteChatsCard />)
    const toggle = await screen.findByRole('switch', {
      name: 'Auto-delete chats created by API requests',
    })
    await waitFor(() => expect(toggle.getAttribute('aria-checked')).toBe('true'))
    failPut = true
    fireEvent.click(toggle)
    await waitFor(() => expect(puts).toHaveLength(1))
    await waitFor(() => expect(toggle.getAttribute('aria-checked')).toBe('true'))
  })
})
