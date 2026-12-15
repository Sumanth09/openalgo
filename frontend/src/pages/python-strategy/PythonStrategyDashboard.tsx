import { useCallback, useEffect, useMemo, useState } from 'react'
import { Activity, ArrowLeft, RefreshCw, ShieldCheck } from 'lucide-react'
import { Link } from 'react-router'
import { pythonStrategyApi } from '@/api/python-strategy'
import type { LogContent, LogFile, PythonStrategy, PythonStrategyContent } from '@/types/python-strategy'
import type { StrategyTelemetrySnapshot } from '@/api/python-strategy'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { Skeleton } from '@/components/ui/skeleton'

type Signal = { symbol: string; kind: string; detail: string }
function parseSignals(log: string): Signal[] {
  const out: Signal[] = []
  let section = ''
  for (const raw of log.split(/\r?\n/)) {
    const line = raw.trim()
    if (line.includes('TOP 10 RANKED')) { section = 'Ranked'; continue }
    if (line.startsWith('TARGET=')) section = 'Selected'
    if (line.startsWith('WOULD CONSIDER BUY:')) section = 'Consider buy'
    if (line.startsWith('WOULD EXIT:')) section = 'Would exit'
    if (['TARGET=', 'WOULD CONSIDER BUY:', 'WOULD EXIT:'].some(x => line.startsWith(x))) {
      const values = line.slice(line.indexOf(':') + 1).replace(/[=\[\]'"]/g, '').split(',').map(x => x.trim()).filter(Boolean)
      values.forEach(symbol => out.push({ symbol, kind: section, detail: 'Dry-run recommendation from strategy log' }))
      continue
    }
    if (section === 'Ranked' && line.includes('|') && line.includes('score=')) {
      const p = line.split('|').map(x => x.trim())
      out.push({ symbol: p[0], kind: section, detail: p.slice(1).join(' · ') })
    }
    if (line.startsWith('RUN COMPLETE')) section = ''
  }
  return out
}
function configLines(source: string): string[] {
  return source.split(/\r?\n/).filter(x => /^(?:[A-Z][A-Z0-9_]*(?:RISK|CAPITAL|POSITION|STOP|TARGET|HOLD|REBALANCE|UNIVERSE|SYMBOL|EXECUTE|ANALYZE|ORDER|MAX|EMA|MOMENTUM|ATR)[A-Z0-9_]*\s*=)/i.test(x.trim())).slice(0, 40)
}
export default function PythonStrategyDashboard() {
  const [strategies, setStrategies] = useState<PythonStrategy[]>([])
  const [id, setId] = useState('')
  const [code, setCode] = useState<PythonStrategyContent | null>(null)
  const [files, setFiles] = useState<LogFile[]>([])
  const [logName, setLogName] = useState('')
  const [log, setLog] = useState<LogContent | null>(null)
  const [busy, setBusy] = useState(true)
  const [error, setError] = useState('')
  const [telemetry, setTelemetry] = useState<StrategyTelemetrySnapshot[]>([])
  const [selectedTelemetryId, setSelectedTelemetryId] = useState('')
  const loadTelemetry = useCallback(async () => {
    try {
      const result = await pythonStrategyApi.getStrategyTelemetry()
      const rows = result.strategies || []
      setTelemetry(rows)
      setSelectedTelemetryId(previous => rows.some(row => row.strategy_id === previous) ? previous : (rows[0]?.strategy_id || ''))
    } catch { setTelemetry([]) }
  }, [])
  const selectedTelemetry = telemetry.find(row => row.strategy_id === selectedTelemetryId) || telemetry[0] || null
  const formatMetric = (value: string | number | boolean | null | undefined) => {
    if (value == null) return '—'
    if (typeof value === 'number') return value.toLocaleString('en-IN', { maximumFractionDigits: 2 })
    return String(value)
  }
  const current = strategies.find(s => s.id === id) || null
  const load = useCallback(async (chosen?: string) => {
    setBusy(true); setError('')
    try {
      const list = await pythonStrategyApi.getStrategies()
      setStrategies(list)
      const sid = chosen || id || list[0]?.id || ''
      setId(sid)
      if (!sid) { setCode(null); setFiles([]); setLog(null); return }
      const [c, f] = await Promise.all([pythonStrategyApi.getStrategyContent(sid), pythonStrategyApi.getLogFiles(sid)])
      setCode(c); setFiles(f)
      const latest = f.slice().sort((a,b) => new Date(b.last_modified).getTime() - new Date(a.last_modified).getTime())[0]
      setLogName(latest?.name || '')
      setLog(latest ? await pythonStrategyApi.getLogContent(sid, latest.name) : null)
    } catch { setError('Could not load strategy details. Check that Python Strategies is available, then refresh.') }
    finally { setBusy(false) }
  }, [id])
  const loadSelectedStrategy = useCallback(async (strategyId: string) => {
    try {
      const [c, f] = await Promise.all([pythonStrategyApi.getStrategyContent(strategyId), pythonStrategyApi.getLogFiles(strategyId)])
      setCode(c); setFiles(f)
      const latest = f.slice().sort((a,b) => new Date(b.last_modified).getTime() - new Date(a.last_modified).getTime())[0]
      setLogName(latest?.name || '')
      setLog(latest ? await pythonStrategyApi.getLogContent(strategyId, latest.name) : null)
    } catch { setError('Unable to load selected strategy details.') }
  }, [])
  useEffect(() => { void load(''); void loadTelemetry() }, [load, loadTelemetry])
  useEffect(() => {
    const timer = window.setInterval(() => { void loadTelemetry() }, 5000)
    return () => window.clearInterval(timer)
  }, [loadTelemetry])
  useEffect(() => { if (id) void loadSelectedStrategy(id) }, [id, loadSelectedStrategy])
  const signals = useMemo(() => parseSignals(log?.content || ''), [log])
  const config = useMemo(() => configLines(code?.content || ''), [code])
  const executionOff = /EXECUTE_ORDERS\s*=\s*False|NIFTY500_ENABLE_ANALYZE_ORDERS\s*=\s*["']?NO/i.test(code?.content || '')
  const changeLog = async (name: string) => {
    setLogName(name)
    try { setLog(name ? await pythonStrategyApi.getLogContent(id, name) : null) }
    catch { setError('Unable to open selected log.') }
  }
  if (busy && !strategies.length) return <div className="space-y-4 py-6"><Skeleton className="h-10 w-72" /><Skeleton className="h-32" /><Skeleton className="h-64" /></div>
  return <div className="container mx-auto space-y-6 py-6">
    <div className="flex flex-wrap items-center justify-between gap-3">
      <div><Button variant="ghost" size="sm" asChild><Link to="/python"><ArrowLeft className="mr-2 h-4 w-4" />Python Strategies</Link></Button><h1 className="text-2xl font-bold">Strategy Dashboard</h1><p className="text-sm text-muted-foreground">Status, configuration, schedule, run output and signals for every Python strategy.</p></div>
      <Button variant="outline" onClick={() => void load(id)} disabled={busy}><RefreshCw className="mr-2 h-4 w-4" />Refresh</Button>
    </div>
    {error && <div role="alert" className="rounded border border-destructive/40 p-3 text-sm text-destructive">{error}</div>}

    <Card>
      <CardHeader>
        <CardTitle>Live strategy telemetry</CardTitle>
        <CardDescription>Read-only signals, positions, trades and metrics published by hosted strategies. Refreshes every 5 seconds.</CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        {telemetry.length === 0 ? <p className="text-sm text-muted-foreground">No strategy snapshots received yet. The strategy must publish telemetry to shared Bot-Hosting storage.</p> : <>
          <div className="flex flex-wrap items-center gap-3">
            <label htmlFor="telemetry-strategy" className="text-sm font-medium">Published strategy</label>
            <select id="telemetry-strategy" className="h-10 min-w-64 rounded-md border bg-background px-3 text-sm" value={selectedTelemetry?.strategy_id || ''} onChange={event => setSelectedTelemetryId(event.target.value)}>
              {telemetry.map(row => <option key={row.strategy_id} value={row.strategy_id}>{row.strategy_name || row.strategy_id}</option>)}
            </select>
            <Badge variant="secondary">{selectedTelemetry?.mode || '—'}</Badge>
            <Badge variant="outline">{selectedTelemetry?.status || '—'}</Badge>
            <span className="text-xs text-muted-foreground">Updated {selectedTelemetry?.updated_at ? new Date(selectedTelemetry.updated_at).toLocaleString('en-IN', { timeZone: 'Asia/Kolkata' }) : '—'}</span>
          </div>
          {selectedTelemetry && <>
            <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
              <Card><CardHeader className="pb-2"><CardDescription>BUY signals</CardDescription><CardTitle>{selectedTelemetry.signals?.filter(s => String(s.signal || '').toUpperCase() === 'BUY').length ?? 0}</CardTitle></CardHeader></Card>
              <Card><CardHeader className="pb-2"><CardDescription>SELL signals</CardDescription><CardTitle>{selectedTelemetry.signals?.filter(s => String(s.signal || '').toUpperCase() === 'SELL').length ?? 0}</CardTitle></CardHeader></Card>
              <Card><CardHeader className="pb-2"><CardDescription>Open positions</CardDescription><CardTitle>{selectedTelemetry.positions?.length ?? 0}</CardTitle></CardHeader></Card>
              <Card><CardHeader className="pb-2"><CardDescription>Completed trades</CardDescription><CardTitle>{selectedTelemetry.trades?.length ?? 0}</CardTitle></CardHeader></Card>
            </div>
            <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
              {Object.entries(selectedTelemetry.metrics || {}).map(([key, value]) => <Card key={key}><CardHeader className="pb-2"><CardDescription>{key.replace(/_/g, ' ')}</CardDescription><CardTitle className="text-lg">{formatMetric(value)}</CardTitle></CardHeader></Card>)}
            </div>
            <div>
              <h3 className="mb-2 text-sm font-semibold">BUY / SELL signals</h3>
              {selectedTelemetry.signals?.length ? <div className="overflow-x-auto"><table className="w-full text-sm"><thead><tr className="border-b text-left"><th className="py-2">Symbol</th><th className="py-2">Signal</th><th className="py-2">Price</th><th className="py-2">Reason</th><th className="py-2">Score</th><th className="py-2">Time</th></tr></thead><tbody>{selectedTelemetry.signals.map((signal,i)=><tr key={String(signal.symbol)+String(signal.signal)+i} className="border-b last:border-0"><td className="py-2 font-semibold">{formatMetric(signal.symbol)}</td><td className="py-2"><Badge variant="outline">{formatMetric(signal.signal)}</Badge></td><td className="py-2">{formatMetric(signal.ltp ?? signal.price)}</td><td className="py-2">{formatMetric(signal.reason)}</td><td className="py-2">{formatMetric(signal.score)}</td><td className="py-2 whitespace-nowrap">{formatMetric(signal.timestamp)}</td></tr>)}</tbody></table></div> : <p className="text-sm text-muted-foreground">No current signals published.</p>}
            </div>
            <div>
              <h3 className="mb-2 text-sm font-semibold">Open positions</h3>
              {selectedTelemetry.positions?.length ? <div className="overflow-x-auto"><table className="w-full text-sm"><thead><tr className="border-b text-left"><th className="py-2">Symbol</th><th className="py-2">Side</th><th className="py-2">Qty</th><th className="py-2">Entry</th><th className="py-2">LTP</th><th className="py-2">Stop</th><th className="py-2">Target</th><th className="py-2">Unrealised P&amp;L</th></tr></thead><tbody>{selectedTelemetry.positions.map((position,i)=><tr key={String(position.symbol)+i} className="border-b last:border-0"><td className="py-2 font-semibold">{formatMetric(position.symbol)}</td><td className="py-2">{formatMetric(position.side)}</td><td className="py-2">{formatMetric(position.quantity ?? position.qty)}</td><td className="py-2">{formatMetric(position.entry_price ?? position.entry)}</td><td className="py-2">{formatMetric(position.ltp)}</td><td className="py-2">{formatMetric(position.stop_loss ?? position.stop)}</td><td className="py-2">{formatMetric(position.target_price ?? position.target)}</td><td className="py-2">{formatMetric(position.unrealized_pnl)}</td></tr>)}</tbody></table></div> : <p className="text-sm text-muted-foreground">No open positions.</p>}
            </div>
            <div>
              <h3 className="mb-2 text-sm font-semibold">Completed trades</h3>
              {selectedTelemetry.trades?.length ? <div className="max-h-80 overflow-auto"><table className="w-full text-sm"><thead><tr className="border-b text-left"><th className="py-2">Time</th><th className="py-2">Symbol</th><th className="py-2">Side</th><th className="py-2">Qty</th><th className="py-2">Entry</th><th className="py-2">Exit</th><th className="py-2">P&amp;L</th><th className="py-2">Reason</th></tr></thead><tbody>{selectedTelemetry.trades.slice().reverse().map((trade,i)=><tr key={String(trade.symbol)+String(trade.exit_time ?? trade.timestamp ?? trade.time)+i} className="border-b last:border-0"><td className="py-2 whitespace-nowrap">{formatMetric(trade.exit_time ?? trade.timestamp ?? trade.time)}</td><td className="py-2 font-semibold">{formatMetric(trade.symbol)}</td><td className="py-2">{formatMetric(trade.side)}</td><td className="py-2">{formatMetric(trade.quantity ?? trade.qty)}</td><td className="py-2">{formatMetric(trade.entry_price ?? trade.entry)}</td><td className="py-2">{formatMetric(trade.exit_price ?? trade.exit)}</td><td className="py-2">{formatMetric(trade.realized_pnl ?? trade.pnl)}</td><td className="py-2">{formatMetric(trade.exit_reason ?? trade.reason)}</td></tr>)}</tbody></table></div> : <p className="text-sm text-muted-foreground">No completed trades published.</p>}
            </div>
            {selectedTelemetry.errors?.length ? <div className="rounded border border-destructive/40 p-3 text-sm"><strong>Strategy-reported errors</strong><pre className="mt-2 whitespace-pre-wrap">{JSON.stringify(selectedTelemetry.errors, null, 2)}</pre></div> : null}
          </>}
        </>}
      </CardContent>
    </Card>

    {strategies.length === 0 ? <Card><CardContent className="py-10 text-center">No Python strategies found. <Button asChild className="ml-2"><Link to="/python/new">Add strategy</Link></Button></CardContent></Card> : <>
      <div className="flex items-center gap-3"><span className="text-sm font-medium">Strategy</span><Select value={id} onValueChange={setId}><SelectTrigger className="max-w-md"><SelectValue placeholder="Select strategy" /></SelectTrigger><SelectContent>{strategies.map(s => <SelectItem key={s.id} value={s.id}>{s.name}</SelectItem>)}</SelectContent></Select></div>
      {current && <>
        <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
          <Card><CardHeader className="pb-2"><CardDescription>Status</CardDescription><CardTitle className="capitalize">{current.status}</CardTitle></CardHeader><CardContent><Badge variant={current.status === 'error' ? 'destructive' : 'secondary'}>{current.status_message || current.status}</Badge></CardContent></Card>
          <Card><CardHeader className="pb-2"><CardDescription>Schedule</CardDescription><CardTitle>{current.is_scheduled ? 'Scheduled' : 'Not scheduled'}</CardTitle></CardHeader><CardContent className="text-sm text-muted-foreground">{current.schedule_start_time || '—'}{current.schedule_stop_time ? ' – ' + current.schedule_stop_time : ''} · {current.exchange} · {(current.schedule_days || []).join(', ')}</CardContent></Card>
          <Card><CardHeader className="pb-2"><CardDescription>Last started</CardDescription><CardTitle className="text-base">{current.last_started ? new Date(current.last_started).toLocaleString('en-IN') : 'Never'}</CardTitle></CardHeader><CardContent className="text-sm text-muted-foreground">Last stopped: {current.last_stopped ? new Date(current.last_stopped).toLocaleString('en-IN') : '—'}</CardContent></Card>
          <Card><CardHeader className="pb-2"><CardDescription>Latest run</CardDescription><CardTitle className="text-base">{(log?.content || '').includes('RUN COMPLETE') ? 'Completed' : log ? 'Log available' : 'No run log'}</CardTitle></CardHeader><CardContent className="text-sm text-muted-foreground">{log?.last_updated ? new Date(log.last_updated).toLocaleString('en-IN', { timeZone: 'Asia/Kolkata' }) : 'No timestamp'}</CardContent></Card>
        </div>
        <Card><CardHeader><CardTitle className="flex items-center gap-2"><Activity className="h-5 w-5" />Signals & recommendations</CardTitle><CardDescription>Parsed from the selected strategy's run output. Missing values are not guessed.</CardDescription></CardHeader><CardContent>
          {signals.length ? <div className="overflow-x-auto"><table className="w-full text-sm"><thead><tr className="border-b text-left"><th className="py-2">Symbol</th><th className="py-2">Signal group</th><th className="py-2">Details</th></tr></thead><tbody>{signals.map((s,i)=><tr key={s.kind+s.symbol+i} className="border-b last:border-0"><td className="py-2 font-semibold">{s.symbol}</td><td className="py-2"><Badge variant="outline">{s.kind}</Badge></td><td className="py-2 text-muted-foreground">{s.detail}</td></tr>)}</tbody></table></div> : <p className="text-sm text-muted-foreground">No structured signals found in this log. Raw output is shown below. Entry, stop-loss, target and quantity appear here only when the strategy publishes them.</p>}
        </CardContent></Card>
        <div className="grid gap-4 xl:grid-cols-2">
          <Card><CardHeader><CardTitle>Strategy configuration</CardTitle><CardDescription>{code?.file_name || current.file_name} · {code?.line_count || 0} lines</CardDescription></CardHeader><CardContent>
            <div className="mb-3 flex flex-wrap gap-2"><Badge variant="outline">{current.exchange}</Badge>{executionOff && <Badge><ShieldCheck className="mr-1 h-3 w-3" />Order execution OFF</Badge>}</div>
            {config.length ? <pre className="max-h-80 overflow-auto rounded bg-muted p-3 text-xs leading-5">{config.join('\n')}</pre> : <p className="text-sm text-muted-foreground">No standard configuration constants detected. Use View full code to inspect the complete script.</p>}
            <div className="mt-3 flex gap-2"><Button size="sm" variant="outline" asChild><Link to={'/python/' + current.id + '/edit'}>View full code</Link></Button><Button size="sm" variant="outline" asChild><Link to={'/python/' + current.id + '/schedule'}>Schedule</Link></Button></div>
          </CardContent></Card>
          <Card><CardHeader><CardTitle>Run logs</CardTitle><CardDescription>Latest available log for this strategy.</CardDescription></CardHeader><CardContent>
            {files.length > 0 && <Select value={logName} onValueChange={changeLog}><SelectTrigger><SelectValue placeholder="Choose log file" /></SelectTrigger><SelectContent>{files.map(f=><SelectItem key={f.name} value={f.name}>{f.name}</SelectItem>)}</SelectContent></Select>}
            <pre className="mt-3 max-h-96 overflow-auto whitespace-pre-wrap break-words rounded bg-muted p-3 text-xs leading-5">{log?.content || 'No log output available yet.'}</pre>
          </CardContent></Card>
        </div>
      </>}
    </>}
  </div>
}
