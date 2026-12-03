import { useEffect, useState } from 'react'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Switch } from '@/components/ui/switch'
import { Label } from '@/components/ui/label'
import { useToast } from '@/hooks/use-toast'
import { get, post } from '@/lib/api'
import { t, useLanguage } from '@/lib/i18n'

interface RequestLogSettingsValue {
  detail: boolean
  content: boolean
}

export function RequestLogSettings() {
  useLanguage()
  const [settings, setSettings] = useState<RequestLogSettingsValue | null>(null)
  const [busy, setBusy] = useState(false)
  const { toast } = useToast()

  useEffect(() => {
    let cancelled = false
    get<RequestLogSettingsValue>('/admin/api/request-log-settings')
      .then((d) => !cancelled && setSettings(d))
      .catch(() => {})
    return () => { cancelled = true }
  }, [])

  async function update(patch: Partial<RequestLogSettingsValue>) {
    setBusy(true)
    try {
      const next = await post<RequestLogSettingsValue>('/admin/api/request-log-settings', patch)
      setSettings(next)
      toast({ title: t('已保存'), description: t('新配置立即生效，无需重启。') })
    } catch (e) {
      toast({ title: t('保存失败'), description: String((e as Error)?.message ?? e), variant: 'destructive' })
    } finally {
      setBusy(false)
    }
  }

  if (!settings) return null

  return (
    <Card>
      <CardHeader className="pb-2">
        <CardTitle className="text-base">{t('请求记录')}</CardTitle>
        <CardDescription>
          {t('默认只记录模型 / 耗时 / 结果状态。以下开关即时生效，无需重启。')}
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        <div className="flex items-start justify-between gap-3">
          <div className="space-y-1">
            <Label>{t('记录详细元数据')}</Label>
            <div className="text-xs text-muted-foreground">
              {t('来源 IP / 处理账号 / tokens / 请求类型 / 消息数；开启后请求列表显示对应列。')}
            </div>
          </div>
          <Switch checked={settings.detail} disabled={busy}
            onCheckedChange={(v) => void update({ detail: v })} aria-label={t('记录详细元数据')} />
        </div>
        <div className="flex items-start justify-between gap-3">
          <div className="space-y-1">
            <Label>{t('记录正文')}</Label>
            <div className="text-xs text-muted-foreground">
              {t('请求消息与回复正文，含隐私内容，默认关闭。')}
            </div>
          </div>
          <Switch checked={settings.content} disabled={busy}
            onCheckedChange={(v) => void update({ content: v })} aria-label={t('记录正文')} />
        </div>
      </CardContent>
    </Card>
  )
}
