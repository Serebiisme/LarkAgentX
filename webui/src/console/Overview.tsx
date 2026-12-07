import { AlertCircle, ArrowRight, ArrowUpRight, BellOff, Bot, ChevronDown, ChevronUp, Clock, Loader2, Play, RotateCw, Square, Trash2, User } from 'lucide-react'
import { useCallback, useEffect, useRef, useState } from 'react'
import { type Account, type AccountSchedule, type OutboundMessage, type OutboundPage, type Overview as OverviewData, type Task, api, enc } from '../api'
import { Link, navigate } from '../router'
import { useConsole } from '../store'
import { AccountAvatar, Avatar, Button, Card, Dialog, Empty, Field, Input, Seg, StateBadge, SwitchRow, Tag, attempt, cn, fmtTime, isActive, toast, typeLabel, usePoll } from '../ui'
import { LoginPanel } from './Login'

const BACKEND_LABEL: Record<string, string> = { claude: 'Claude Code', codex: 'Codex', antigravity: 'Antigravity', none: '未接入 Agent' }
const OUTBOUND_PAGE_SIZE = 50

const pad2 = (n: number) => String(n).padStart(2, '0')
function fmtAuditTime(ts: number): string {
  if (!ts) return ''
  const d = new Date(ts * 1000)
  return `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())} ${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`
}

type OutboundSource = 'all' | 'agent' | 'user'
type OutboundRange = '7' | '30' | '0'

function OutboundAuditDialog({
  account: a,
  open,
  initialDays,
  onClose,
}: {
  account: Account
  open: boolean
  initialDays: OutboundRange
  onClose: () => void
}) {
  const [source, setSource] = useState<OutboundSource>('all')
  const [days, setDays] = useState<OutboundRange>(initialDays)
  const [messages, setMessages] = useState<OutboundMessage[]>([])
  const [counts, setCounts] = useState<{ all: number; agent: number; user: number } | null>(null)
  const [hasMore, setHasMore] = useState(false)
  const [nextBefore, setNextBefore] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)
  const [loadingMore, setLoadingMore] = useState(false)
  const [expanded, setExpanded] = useState<Record<number, boolean>>({})
  const reqSeq = useRef(0)

  const fetchPage = useCallback(
    async (opts: { before?: string | null; append?: boolean } = {}) => {
      const seq = ++reqSeq.current
      const p = new URLSearchParams({
        source,
        days,
        limit: String(OUTBOUND_PAGE_SIZE),
      })
      if (opts.before) p.set('before', opts.before)
      if (opts.append) setLoadingMore(true)
      else setLoading(true)
      try {
        const res = await api<OutboundPage>('GET', `/accounts/${enc(a.id)}/outbound?${p}`)
        if (seq !== reqSeq.current) return
        setCounts(res.counts)
        setHasMore(res.has_more)
        setNextBefore(res.next_before)
        setMessages((cur) => (opts.append ? [...cur, ...res.messages] : res.messages))
      } catch (e) {
        if (seq !== reqSeq.current) return
        toast((e as Error).message || '加载发出消息记录失败', true)
      } finally {
        if (seq === reqSeq.current) {
          if (opts.append) setLoadingMore(false)
          else setLoading(false)
        }
      }
    },
    [a.id, source, days],
  )

  useEffect(() => {
    if (!open) return
    void fetchPage()
  }, [open, fetchPage])

  const base = `/a/${enc(a.id)}`
  const rangeLabel = days === '7' ? '近 7 天' : days === '30' ? '近 30 天' : '全部历史'

  return (
    <Dialog open={open} onClose={onClose} title="全部发出消息记录" width="max-w-3xl">
      <div className="flex flex-col gap-3">
        <div className="flex flex-wrap items-center justify-between gap-2 text-caption text-fg-3">
          <span>
            {counts
              ? `${rangeLabel}共发出 ${counts.all.toLocaleString()} 条（Agent 自动 ${counts.agent.toLocaleString()} · 本人 ${counts.user.toLocaleString()}），含已开启免打扰会话`
              : '包含全部已发送及同步记录（含已开启免打扰会话）'}
          </span>
          <Button size="sm" variant="ghost" disabled={loading} onClick={() => void fetchPage()}>
            <RotateCw className={cn(loading && 'spin')} />
            刷新
          </Button>
        </div>

        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-line-1 pb-3">
          <Seg<OutboundSource>
            value={source}
            onChange={(v) => setSource(v)}
            options={[
              { value: 'all', label: counts ? `全部 · ${counts.all}` : '全部' },
              { value: 'agent', label: counts ? `仅 Agent · ${counts.agent}` : '仅 Agent' },
              { value: 'user', label: counts ? `仅本人 · ${counts.user}` : '仅本人' },
            ]}
          />
          <Seg<OutboundRange>
            value={days}
            onChange={(v) => setDays(v)}
            options={[
              { value: '7', label: '近 7 天' },
              { value: '30', label: '近 30 天' },
              { value: '0', label: '全部历史' },
            ]}
          />
        </div>

        <div className="page-scroll max-h-[58dvh] -mx-1 px-1">
          {loading && !messages.length ? (
            <div className="flex items-center justify-center gap-2 py-14 text-small text-fg-3">
              <Loader2 className="size-4 spin" />
              正在加载发出记录…
            </div>
          ) : !messages.length ? (
            <Empty
              title={
                source === 'agent'
                  ? `${rangeLabel}没有 Agent 自动发出的消息`
                  : source === 'user'
                    ? `${rangeLabel}没有本人发出的消息`
                    : `${rangeLabel}没有发出消息记录`
              }
            >
              切换时间范围或来源筛选可查看更多历史记录。
            </Empty>
          ) : (
            <ul className="flex flex-col gap-2.5 pb-1">
              {messages.map((m) => {
                const text = m.content || typeLabel(m.type)
                const isLong = text.length > 140 || text.split('\n').length > 3
                const isExpanded = Boolean(expanded[m.id])
                const showRawName = Boolean(m.chat_alias && m.chat_raw_name && m.chat_raw_name !== m.chat_alias)
                const showChatId = m.chat !== m.chat_id
                return (
                  <li key={m.id} className="rounded-md border border-line-1 bg-surface-1/60 p-3">
                    <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                      {m.agent ? (
                        <span className="inline-flex h-5 shrink-0 items-center gap-1 rounded-full bg-accent-soft px-2 text-micro font-medium text-accent">
                          <Bot className="size-3" />
                          Agent 自动
                        </span>
                      ) : (
                        <span className="inline-flex h-5 shrink-0 items-center gap-1 rounded-full bg-fill-2 px-2 text-micro font-medium text-fg-2">
                          <User className="size-3" />
                          本人
                        </span>
                      )}

                      <span className="min-w-0 truncate text-small font-medium text-fg-1" title={m.chat}>
                        {m.chat}
                      </span>

                      {showRawName && (
                        <span className="max-w-44 truncate text-micro text-fg-3" title={`原名：${m.chat_raw_name}`}>
                          ({m.chat_raw_name})
                        </span>
                      )}

                      {showChatId && (
                        <span className="font-mono text-micro text-fg-3" title={`会话 ID：${m.chat_id}`}>
                          ID: {m.chat_id}
                        </span>
                      )}

                      {m.chat_muted && (
                        <span className="inline-flex h-5 shrink-0 items-center gap-1 rounded-full bg-warning-soft px-2 text-micro font-medium text-warning">
                          <BellOff className="size-3" />
                          已免打扰
                        </span>
                      )}

                      <div className="ml-auto flex shrink-0 items-center gap-2">
                        {!m.chat_muted && (
                          <button
                            type="button"
                            onClick={() => {
                              onClose()
                              navigate(`${base}/chats/${enc(m.chat_id)}`)
                            }}
                            className="inline-flex items-center gap-0.5 text-micro text-fg-3 hover:text-fg-1"
                          >
                            会话
                            <ArrowUpRight className="size-3" />
                          </button>
                        )}
                        <span className="tabular text-caption text-fg-3">{fmtAuditTime(m.time)}</span>
                      </div>
                    </div>

                    <div
                      className={cn(
                        'mt-2 rounded-sm bg-surface-3 px-3 py-2 text-small break-words whitespace-pre-wrap text-fg-1 ring-1 ring-line-1',
                        !isExpanded && isLong && 'line-clamp-3',
                        !m.content && 'italic text-fg-3',
                      )}
                    >
                      {text}
                    </div>

                    {isLong && (
                      <div className="mt-1.5 flex justify-end">
                        <button
                          type="button"
                          onClick={() => setExpanded((cur) => ({ ...cur, [m.id]: !cur[m.id] }))}
                          className="inline-flex items-center gap-1 text-caption font-medium text-accent hover:underline"
                        >
                          {isExpanded ? (
                            <>
                              收起
                              <ChevronUp className="size-3.5" />
                            </>
                          ) : (
                            <>
                              展开全文
                              <ChevronDown className="size-3.5" />
                            </>
                          )}
                        </button>
                      </div>
                    )}
                  </li>
                )
              })}
            </ul>
          )}

          {hasMore && nextBefore && (
            <div className="mt-3 flex justify-center pb-1">
              <Button size="sm" disabled={loadingMore} onClick={() => void fetchPage({ before: nextBefore, append: true })}>
                {loadingMore ? (
                  <>
                    <Loader2 className="size-3.5 spin" />
                    加载中…
                  </>
                ) : (
                  '加载更早记录'
                )}
              </Button>
            </div>
          )}
          {!hasMore && messages.length > 0 && (
            <p className="mt-2 pb-1 text-center text-micro text-fg-4">已显示全部 {messages.length} 条记录</p>
          )}
        </div>
      </div>
    </Dialog>
  )
}

/**
 * 近 7 天收发： 分组柱形。规范来自 dataviz: 柱宽封顶 24px、顶部 4px 圆角、相邻柱留 2px 缝、
 * 发丝网格、两个系列必有图例、每天一个悬停提示，另有一张给读屏器的表。两色已跑过校验脚本。
 */
function WeekChart({ days, onOpenOutbound }: { days: OverviewData['days']; onOpenOutbound: () => void }) {
  const [hover, setHover] = useState<number | null>(null)
  const peak = Math.max(1, ...days.flatMap((d) => [d.in, d.out]))
  const step = peak <= 4 ? 1 : peak <= 20 ? 5 : peak <= 100 ? 25 : 10 ** Math.floor(Math.log10(peak))
  const top = Math.ceil(peak / step) * step
  const ticks = top % 2 === 0 ? [top, top / 2, 0] : [top, 0]      // 消息数是整数,刻度不能出现 0.5
  const empty = days.every((d) => !d.in && !d.out)
  const H = 136
  const total = days.reduce((n, d) => ({ in: n.in + d.in, out: n.out + d.out }), { in: 0, out: 0 })
  return (
    <Card>
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 px-5 pt-4">
        <h2 className="flex-1 text-body font-medium">近 7 天消息</h2>
        <span className="flex items-center gap-1.5 text-caption text-fg-2"><i className="size-2 rounded-[2px] bg-chart-in" />收到 <b className="tabular font-medium text-fg-1">{total.in}</b></span>
        <button
          type="button"
          onClick={onOpenOutbound}
          title="点击查看近 7 天全部发出消息记录（含免打扰会话）"
          className="press -mr-1.5 inline-flex cursor-pointer items-center gap-1.5 rounded-full px-2 py-0.5 text-caption text-fg-2 transition-colors hover:bg-fill-2 hover:text-fg-1"
        >
          <i className="size-2 rounded-[2px] bg-chart-out" />
          发出 <b className="tabular font-medium text-fg-1">{total.out}</b>
          <ArrowRight className="size-3 text-fg-3" />
        </button>
      </div>
      <div className="relative mt-3 px-5 pb-3" aria-hidden="true">
        <div className="relative ml-7" style={{ height: H }}>
          {ticks.map((t) => (
            <div key={t} className="absolute inset-x-0 border-t border-line-1" style={{ top: H - (t / top) * H }}>
              <span className="tabular absolute -top-2 -left-7 w-5 text-right text-micro text-fg-4">{t}</span>
            </div>
          ))}
          {empty && <div className="absolute inset-0 grid place-items-center text-caption text-fg-3">近 7 天没有消息</div>}
          <div className="absolute inset-0 grid grid-cols-7">
            {days.map((d, i) => (
              <div key={d.date} className={cn('relative flex items-end justify-center gap-0.5 rounded-t-sm', hover === i && 'bg-fill-1')} onMouseEnter={() => setHover(i)} onMouseLeave={() => setHover(null)}>
                {[[d.in, 'bg-chart-in'], [d.out, 'bg-chart-out']].map(([n, color]) => (
                  <i key={color as string} className={cn('block w-full max-w-5 rounded-t-xs', color as string)} style={{ height: (n as number) ? Math.max(2, ((n as number) / top) * H) : 0 }} />
                ))}
                {hover === i && (
                  <div className="pointer-events-none absolute bottom-full z-10 mb-1 rounded-sm bg-invert px-2 py-1 text-caption whitespace-nowrap text-invert-fg">
                    {d.date} · 收到 {d.in} · 发出 {d.out}
                  </div>
                )}
              </div>
            ))}
          </div>
        </div>
        <div className="mt-1.5 ml-7 grid grid-cols-7">
          {days.map((d) => <span key={d.date} className="tabular text-center text-micro text-fg-3">{d.date}</span>)}
        </div>
      </div>
      <table className="sr-only">
        <caption>近 7 天每天收到和发出的消息数</caption>
        <thead><tr><th>日期</th><th>收到</th><th>发出</th></tr></thead>
        <tbody>{days.map((d) => <tr key={d.date}><td>{d.date}</td><td>{d.in}</td><td>{d.out}</td></tr>)}</tbody>
      </table>
    </Card>
  )
}

/** 定时任务: agent 或 lark task add 创建,到点后交给创建它的那个会话处理 */
function Tasks({ account: a }: { account: Account }) {
  const [tasks, setTasks] = useState<Task[] | null>(null)
  const base = `/accounts/${enc(a.id)}/tasks`
  const load = () => api<Task[]>('GET', base).then(setTasks).catch(() => undefined)
  useEffect(() => void load(), [a.id])
  usePoll(() => void load(), 10000)
  const remove = (t: Task) => attempt(async () => {
    await api('DELETE', `${base}/${t.id}`)
    await load()
    toast('已删除定时任务')
  })
  return (
    <Card>
      <div className="flex flex-wrap items-baseline justify-between gap-x-4 px-5 pt-4 pb-2">
        <h2 className="text-body font-medium">定时任务</h2>
        <span className="text-caption text-fg-3">账号运行时才会执行</span>
      </div>
      {tasks && !tasks.length ? (
        <p className="px-5 pb-4 text-small text-fg-3">还没有定时任务。可以在飞书里让 Agent 安排，比如「30 分钟后提醒我交周报」，也可以用 lark task add 创建。</p>
      ) : (
        <ul className="pb-2">
          {tasks?.map((t) => (
            <li key={t.id} className="flex items-center gap-3 px-5 py-2">
              <span className="tabular w-32 shrink-0 text-small text-fg-2">{t.when}</span>
              <span className="min-w-0 flex-1 truncate text-small">{t.content}</span>
              <Tag className="hidden max-w-32 truncate md:inline-flex">{t.chat}</Tag>
              <Button size="icon-sm" variant="ghost" aria-label="删除这个定时任务" onClick={() => remove(t)}><Trash2 /></Button>
            </li>
          ))}
        </ul>
      )}
    </Card>
  )
}

const WEEKDAYS: { id: number; short: string; label: string }[] = [
  { id: 1, short: '一', label: '周一' },
  { id: 2, short: '二', label: '周二' },
  { id: 3, short: '三', label: '周三' },
  { id: 4, short: '四', label: '周四' },
  { id: 5, short: '五', label: '周五' },
  { id: 6, short: '六', label: '周六' },
  { id: 7, short: '日', label: '周日' },
]

function formatDaysLabel(days: number[]): string {
  const sorted = [...days].sort((a, b) => a - b)
  if (sorted.length === 7) return '每天'
  if (sorted.join(',') === '1,2,3,4,5') return '工作日'
  if (sorted.join(',') === '6,7') return '周末'
  return sorted.map((d) => WEEKDAYS.find((w) => w.id === d)?.label ?? '').filter(Boolean).join('、') || '未选择'
}

function ScheduleDialog({
  account: a,
  open,
  onClose,
  onSaved,
}: {
  account: Account
  open: boolean
  onClose: () => void
  onSaved: () => Promise<void>
}) {
  const initial: AccountSchedule = a.schedule ?? {
    enabled: false,
    start_time: '09:00',
    stop_enabled: false,
    stop_time: '19:00',
    days: [1, 2, 3, 4, 5],
    days_label: '工作日',
    next_start: '',
    next_stop: '',
  }
  const [enabled, setEnabled] = useState(initial.enabled)
  const [startTime, setStartTime] = useState(initial.start_time || '09:00')
  const [stopEnabled, setStopEnabled] = useState(initial.stop_enabled)
  const [stopTime, setStopTime] = useState(initial.stop_time || '19:00')
  const [days, setDays] = useState<number[]>(initial.days.length ? initial.days : [1, 2, 3, 4, 5])
  const [saving, setSaving] = useState(false)

  const toggleDay = (id: number) => {
    setDays((cur) => (cur.includes(id) ? cur.filter((d) => d !== id) : [...cur, id].sort((x, y) => x - y)))
  }

  const sameDays = (target: number[]) =>
    days.length === target.length && target.every((d) => days.includes(d))

  const invalidDays = enabled && days.length === 0
  const sameTime = enabled && stopEnabled && startTime === stopTime

  const save = () => attempt(async () => {
    if (saving || invalidDays || sameTime) return
    setSaving(true)
    try {
      const saved = await api<AccountSchedule>('PUT', `/accounts/${enc(a.id)}/schedule`, {
        enabled,
        start_time: startTime,
        stop_enabled: stopEnabled,
        stop_time: stopTime,
        days,
      })
      await onSaved()
      onClose()
      if (saved.enabled) {
        toast(`已启用定时开启（${saved.days_label} ${saved.start_time}${saved.stop_enabled ? ` – ${saved.stop_time}` : ''}）`)
      } else {
        toast('已关闭定时开启')
      }
    } finally {
      setSaving(false)
    }
  })

  return (
    <Dialog open={open} onClose={onClose} title="定时开启配置">
      <form
        className="flex flex-col gap-4"
        onSubmit={(e) => {
          e.preventDefault()
          void save()
        }}
      >
        <div className="rounded-md bg-fill-1 px-3.5 ring-1 ring-line-1">
          <SwitchRow
            title="启用定时开启"
            hint="到点后自动启动当前账号；需本机服务保持运行且账号已完成登录。"
            checked={enabled}
            onChange={setEnabled}
          />
        </div>

        <div className={cn('flex flex-col gap-4 transition-opacity', !enabled && 'opacity-55')}>
          <Field label="开启时间" hint="按本机时间触发（24 小时制）。">
            <Input
              type="time"
              value={startTime}
              onChange={(e) => setStartTime(e.target.value || '09:00')}
              className="w-40 tabular"
            />
          </Field>

          <div className="flex flex-col gap-2">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="text-small font-medium text-fg-1">重复周期</span>
              <div className="flex items-center gap-1">
                {[
                  { label: '每天', value: [1, 2, 3, 4, 5, 6, 7] },
                  { label: '工作日', value: [1, 2, 3, 4, 5] },
                  { label: '周末', value: [6, 7] },
                ].map((preset) => (
                  <button
                    key={preset.label}
                    type="button"
                    onClick={() => setDays(preset.value)}
                    className={cn(
                      'press h-6 rounded-full px-2.5 text-caption',
                      sameDays(preset.value) ? 'bg-invert text-invert-fg' : 'bg-fill-2 text-fg-2 hover:text-fg-1',
                    )}
                  >
                    {preset.label}
                  </button>
                ))}
              </div>
            </div>
            <div className="grid grid-cols-7 gap-1.5">
              {WEEKDAYS.map((w) => {
                const active = days.includes(w.id)
                return (
                  <button
                    key={w.id}
                    type="button"
                    onClick={() => toggleDay(w.id)}
                    aria-pressed={active}
                    className={cn(
                      'press h-8 rounded-sm text-small font-medium',
                      active ? 'bg-accent text-accent-fg' : 'bg-fill-2 text-fg-2 hover:bg-fill-3 hover:text-fg-1',
                    )}
                  >
                    {w.short}
                  </button>
                )
              })}
            </div>
            {invalidDays && <p className="text-caption text-danger">请至少选择一个重复日期。</p>}
          </div>

          <div className="rounded-md bg-fill-1 px-3.5 ring-1 ring-line-1">
            <SwitchRow
              title="同时设置定时停止（可选）"
              hint="到点后自动停止该账号，适合仅在工作时段运行。"
              checked={stopEnabled}
              onChange={setStopEnabled}
            />
            {stopEnabled && (
              <div className="border-t border-line-1 pt-2.5 pb-3.5">
                <Field label="停止时间">
                  <Input
                    type="time"
                    value={stopTime}
                    onChange={(e) => setStopTime(e.target.value || '19:00')}
                    className="w-40 tabular"
                  />
                </Field>
                {sameTime && <p className="mt-1.5 text-caption text-danger">定时开启和定时停止时间不能相同。</p>}
              </div>
            )}
          </div>
        </div>

        <div className="rounded-sm bg-fill-2 px-3 py-2 text-caption text-fg-2">
          {enabled
            ? `计划预览：${formatDaysLabel(days)} ${startTime} 自动开启${stopEnabled ? `，${stopTime} 自动停止` : ''}。`
            : '当前未启用定时开启，账号仅支持手动启停或随服务自启。'}
        </div>

        <div className="flex items-center justify-end gap-2">
          <Button variant="secondary" disabled={saving} onClick={onClose}>取消</Button>
          <Button variant="primary" type="submit" disabled={saving || invalidDays || sameTime}>
            {saving ? '保存中…' : '保存'}
          </Button>
        </div>
      </form>
    </Dialog>
  )
}

export function Overview({ account: a }: { account: Account }) {
  const { refresh } = useConsole()
  const [data, setData] = useState<OverviewData | null>(null)
  const [login, setLogin] = useState(false)
  const [scheduleOpen, setScheduleOpen] = useState(false)
  const [outboundOpen, setOutboundOpen] = useState(false)
  const [outboundInitialDays, setOutboundInitialDays] = useState<OutboundRange>('7')
  const load = () => api<OverviewData>('GET', `/accounts/${enc(a.id)}/overview`).then(setData).catch(() => {})
  useEffect(() => void load(), [a.id])
  usePoll(() => void load(), 5000)

  const openOutbound = (range: OutboundRange) => {
    setOutboundInitialDays(range)
    setOutboundOpen(true)
  }

  const act = (what: 'start' | 'stop' | 'restart') => attempt(async () => {
    await api('POST', `/accounts/${enc(a.id)}/${what}`)
    await refresh()
  })
  const running = isActive(a.state)
  const base = `/a/${enc(a.id)}`
  const stats = data && [
    { n: data.counts.in, label: '收到消息' },
    { n: data.counts.out, label: '发出消息', onClick: () => openOutbound('0') },
    { n: data.chats, label: '会话' },
    { n: data.sessions.length, label: 'Agent 会话' },
  ]

  return (
    <div className="page-scroll h-full">
      <div className="fade-in mx-auto flex w-full max-w-[960px] flex-col gap-4 px-6 py-8">
        <div className="flex flex-wrap items-center gap-x-4 gap-y-3">
          <AccountAvatar account={a} size="xl" />
          <div className="min-w-0 flex-1">
            <div className="flex flex-wrap items-center gap-2">
              <h1 className="truncate text-title font-medium">{a.name}</h1>
              <StateBadge state={a.state} />
            </div>
            <p className="truncate text-small text-fg-3">
              {[a.company, a.region_label, BACKEND_LABEL[a.backend] ?? a.backend].filter(Boolean).join(' · ')}
              {running && a.queue.busy + a.queue.queued > 0 && ` · 处理中 ${a.queue.busy}，排队 ${a.queue.queued}`}
            </p>
            {a.schedule?.enabled && (
              <p className="mt-1 flex flex-wrap items-center gap-x-1.5 text-caption text-accent">
                <Clock className="size-3 shrink-0" />
                <span>
                  定时开启：{a.schedule.days_label} {a.schedule.start_time}
                  {a.schedule.stop_enabled ? `（${a.schedule.stop_time} 停止）` : ''}
                  {a.schedule.next_start ? ` · 下次开启 ${a.schedule.next_start}` : ''}
                </span>
              </p>
            )}
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <Button
              variant="secondary"
              onClick={() => setScheduleOpen(true)}
              className={cn(a.schedule?.enabled && 'bg-accent-soft text-accent ring-accent/35 hover:bg-accent-soft/80')}
            >
              <Clock />
              {a.schedule?.enabled
                ? `定时 ${a.schedule.start_time}${a.schedule.stop_enabled ? `–${a.schedule.stop_time}` : ''}`
                : '定时开启'}
            </Button>
            {running ? (
              <>
                <Button onClick={() => act('restart')}><RotateCw />重启</Button>
                <Button onClick={() => act('stop')}><Square />停止</Button>
              </>
            ) : a.has_credentials && a.state !== 'login_required' && (
              <Button variant="primary" onClick={() => act('start')}><Play />启动</Button>
            )}
            {!running && (
              <Button variant={a.has_credentials && a.state !== 'login_required' ? 'ghost' : 'primary'} onClick={() => setLogin(true)}>{a.has_credentials ? '重新登录' : '扫码登录'}</Button>
            )}
          </div>
        </div>

        {a.error && !['running', 'reconnecting'].includes(a.state) && (
          <div className="flex items-start gap-2.5 rounded-md bg-danger-soft px-4 py-3 text-small text-danger">
            <AlertCircle className="mt-0.5 size-4 shrink-0" />
            <span className="min-w-0 flex-1 break-words whitespace-pre-line">{a.state === 'login_required' ? '登录已失效，请重新扫码登录。' : a.error}</span>
          </div>
        )}

        {stats ? (
          <Card className="grid grid-cols-2 divide-line-1 overflow-hidden md:grid-cols-4 md:divide-x">
            {stats.map((s) =>
              s.onClick ? (
                <button
                  key={s.label}
                  type="button"
                  onClick={s.onClick}
                  title="点击查看全部发出消息记录（含免打扰会话）"
                  className="group cursor-pointer px-5 py-4 text-left transition-colors hover:bg-fill-1"
                >
                  <div className="tabular text-heading font-medium">{s.n.toLocaleString()}</div>
                  <div className="flex items-center gap-1 text-caption text-fg-3 group-hover:text-fg-1">
                    <span>{s.label}</span>
                    <span className="text-micro text-accent">查看明细</span>
                    <ArrowRight className="size-3 text-accent" />
                  </div>
                </button>
              ) : (
                <div key={s.label} className="px-5 py-4">
                  <div className="tabular text-heading font-medium">{s.n.toLocaleString()}</div>
                  <div className="text-caption text-fg-3">{s.label}</div>
                </div>
              ),
            )}
          </Card>
        ) : <Card className="h-[92px] animate-pulse" />}

        {data ? <WeekChart days={data.days} onOpenOutbound={() => openOutbound('7')} /> : <Card className="h-[230px] animate-pulse" />}

        <Tasks account={a} />

        <Card>
          <div className="flex items-center justify-between px-5 pt-4 pb-2">
            <h2 className="text-body font-medium">最近消息</h2>
            <Link to={`${base}/chats`} className="inline-flex items-center gap-1 text-small text-fg-3 no-underline hover:text-fg-1">
              全部聊天记录 <ArrowRight className="size-3.5" />
            </Link>
          </div>
          {data && !data.recent.length ? (
            <Empty title="还没有消息">启动账号后，收到的消息会出现在这里。</Empty>
          ) : (
            <ul className="pb-2">
              {data?.recent.map((m) => (
                <li key={m.id}>
                  <button type="button" onClick={() => navigate(`${base}/chats/${enc(m.chat_id)}`)} className="flex w-full items-center gap-3 px-5 py-2 text-left hover:bg-fill-1">
                    <Avatar src={m.direction === 'out' ? a.avatar : m.sender_id ? `/api/accounts/${enc(a.id)}/avatars/user/${m.sender_id}` : ''} name={m.direction === 'out' ? a.name : m.sender} size="sm" />
                    <span className="w-28 shrink-0 truncate text-small font-medium">{m.direction === 'out' ? '我' : m.sender}</span>
                    <span className="min-w-0 flex-1 truncate text-small text-fg-2">{m.content || typeLabel(m.type)}</span>
                    <Tag className="hidden max-w-32 truncate md:inline-flex">{m.chat}</Tag>
                    <span className="tabular w-20 shrink-0 text-right text-caption text-fg-3">{fmtTime(m.time)}</span>
                  </button>
                </li>
              ))}
            </ul>
          )}
        </Card>
      </div>
      {scheduleOpen && (
        <ScheduleDialog
          key={`${a.id}-${a.schedule?.enabled}-${a.schedule?.start_time}-${a.schedule?.stop_enabled}-${a.schedule?.stop_time}-${(a.schedule?.days ?? []).join(',')}`}
          account={a}
          open={scheduleOpen}
          onClose={() => setScheduleOpen(false)}
          onSaved={refresh}
        />
      )}
      {outboundOpen && (
        <OutboundAuditDialog
          key={`${a.id}-${outboundInitialDays}`}
          account={a}
          open={outboundOpen}
          initialDays={outboundInitialDays}
          onClose={() => setOutboundOpen(false)}
        />
      )}
      <Dialog open={login} onClose={() => setLogin(false)} title="扫码登录">
        {login && (
          <LoginPanel
            accountId={a.id}
            region={a.region}
            onDone={async () => {
              setLogin(false)
              await refresh()
              toast('登录成功')
            }}
          />
        )}
      </Dialog>
    </div>
  )
}
