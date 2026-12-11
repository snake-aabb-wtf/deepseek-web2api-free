import { useEffect, useState } from 'react'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Label } from '@/components/ui/label'
import { Switch } from '@/components/ui/switch'
import { useToast } from '@/hooks/use-toast'
import { get, put } from '@/lib/api'
import { t, useLanguage } from '@/lib/i18n'

interface RuntimeSettings {
  auto_delete_upstream_sessions: boolean
}

export function AutoDeleteChatsCard() {
  useLanguage()
  const [enabled, setEnabled] = useState<boolean | null>(null)
  const [saving, setSaving] = useState(false)
  const { toast } = useToast()

  useEffect(() => {
    let cancelled = false
    get<RuntimeSettings>('/admin/api/runtime-settings')
      .then((settings) => {
        if (!cancelled) setEnabled(Boolean(settings.auto_delete_upstream_sessions))
      })
      .catch((error: unknown) => {
        if (cancelled) return
        const message = error instanceof Error ? error.message : String(error)
        toast({ title: t('加载设置失败'), description: message, variant: 'destructive' })
      })
    return () => {
      cancelled = true
    }
  }, [toast])

  async function onChange(next: boolean) {
    const previous = enabled
    setEnabled(next)
    setSaving(true)
    try {
      const saved = await put<RuntimeSettings>('/admin/api/runtime-settings', {
        auto_delete_upstream_sessions: next,
      })
      setEnabled(Boolean(saved.auto_delete_upstream_sessions))
      toast({ title: t('已保存') })
    } catch (error: unknown) {
      setEnabled(previous)
      const message = error instanceof Error ? error.message : String(error)
      toast({ title: t('保存失败'), description: message, variant: 'destructive' })
    } finally {
      setSaving(false)
    }
  }

  return (
    <Card>
      <CardHeader className="pb-2">
        <CardTitle className="text-base">{t('上游会话')}</CardTitle>
        <CardDescription>
          {t('请求结束后删除本代理新建的 DeepSeek 网页会话，避免占满账号里的聊天列表。带会话标识且仍在缓存中的多轮对话会保留，直到缓存过期。网页端自己发起的聊天不会被删除。默认开启。')}
        </CardDescription>
      </CardHeader>
      <CardContent>
        <div className="flex items-center justify-between gap-4">
          <Label htmlFor="auto-delete-upstream-sessions">{t('自动删除 API 创建的聊天')}</Label>
          <Switch
            id="auto-delete-upstream-sessions"
            checked={enabled === true}
            disabled={enabled === null || saving}
            onCheckedChange={onChange}
          />
        </div>
        <p className="mt-2 text-xs text-muted-foreground">
          {t('保存到 data/runtime_settings.json，修改后立即生效，无需重启。')}
        </p>
      </CardContent>
    </Card>
  )
}
