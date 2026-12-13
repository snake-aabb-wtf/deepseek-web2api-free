import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, screen, waitFor } from '@testing-library/react'
import { useLangStore } from '@/stores/lang'
import RequestsPage from '@/pages/RequestsPage'

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

function record(partial: Record<string, unknown>) {
  return {
    at: 1_700_000_000,
    iso: '2023-11-14T22:13:20+08:00',
    model: 'deepseek-chat',
    outcome: 'completed',
    elapsed_ms: 120,
    ...partial,
  }
}

beforeEach(() => {
  try {
    localStorage.clear()
  } catch {
    // storage unavailable
  }
  useLangStore.setState({ lang: 'zh' })
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url.includes('/admin/api/request-log-settings')) {
        return json({ detail: false, content: false })
      }
      if (url.includes('/admin/api/requests')) {
        return json({
          total: 3,
          rows: [
            record({ model: 'm-email', account: 'pool@example.com', account_id: 'acc-email' }),
            record({ model: 'm-id', account: '', account_id: 'acc-only' }),
            record({ model: 'm-none' }),
          ],
        })
      }
      return json({ detail: 'not mocked' }, 500)
    }),
  )
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

function accountCell(model: string): string {
  const row = screen.getByText(model).closest('tr')
  if (!row) throw new Error(`missing row for ${model}`)
  const headers = [...row.closest('table')!.querySelectorAll('th')].map((th) => th.textContent)
  const index = headers.indexOf('处理账号')
  return row.children[index]?.textContent ?? ''
}

describe('request list account column', () => {
  it('stays visible when detail logging is off and falls back to account id', async () => {
    render(<RequestsPage />)

    await waitFor(() => expect(screen.getByText('m-email')).toBeTruthy())

    const headers = screen.getAllByRole('columnheader').map((h) => h.textContent)
    expect(headers).toContain('处理账号')
    expect(headers).not.toContain('来源 IP')
    expect(headers).not.toContain('类型')
    expect(headers).not.toContain('输入/输出')

    expect(accountCell('m-email')).toBe('pool@example.com')
    expect(accountCell('m-id')).toBe('acc-only')
    expect(accountCell('m-none')).toBe('—')
    expect(screen.getByText('pool@example.com').getAttribute('title')).toBe('acc-email')
  })
})
