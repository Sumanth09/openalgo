import { useEffect, useMemo, useState } from 'react'
import { Activity, ArrowLeft, RefreshCw, ShieldCheck, Search } from 'lucide-react'
import { Link } from 'react-router'
import { webClient } from '@/api/client'
import { pythonStrategyApi } from '@/api/python-strategy'
import type { LogContent, LogFile, PythonStrategy, PythonStrategyContent } from '@/types/python-strategy'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { Skeleton } from '@/components/ui/skeleton'
import { Input } from '@/components/ui/input'

type Signal = { symbol: string; kind: string; detail: string }
type PaperPosition = { symbol: string; quantity: number; entry_price: number; last_price: number; entry_time: string }
type PaperSummary = { total_pnl: number; unrealised_pnl: number; realised_pnl: number; cash_balance: number; portfolio_value: number }
type PaperState = { status: string; portfolio?: { positions: PaperPosition[]; trades: unknown[] }; summary?: PaperSummary; target_symbols?: string[]; message?: string; warning?: string }
function parseSignals(log: string): Signal[] {
  const out: Signal[] = []
  let section = ''
  let rebalanceDue: boolean | null = null
  for (const raw of log.split(/\r?\n/)) {
    // Strategy log timestamps are prepended to every line. Strip them before
    // looking for section headers, target declarations, or ranked symbols.
    const line = raw.trim().replace(/^\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\s+IST\s+/, '')
    if (!line) continue
    const rebalanceMatch = line.match(/\bREBALANCE_DUE\s*=\s*(True|False)\b/i)
    if (rebalanceMatch) rebalanceDue = rebalanceMatch[1].toLowerCase() === 'true'
    if (line.includes('TOP 10 RANKED')) { section = 'Ranked'; continue }

    const targetMatch = line.match(/\b(TARGET=|WOULD CONSIDER BUY:|WOULD EXIT:)\s*(.*)$/)
    if (targetMatch) {
      const marker = targetMatch[1]
      // WOULD CONSIDER BUY is printed on every run by the current strategy,
      // including runs where its 40-session rebalance is not due. In that case
      // the TARGET line above is the existing holding list, not a fresh BUY.
      if (marker.startsWith('WOULD CONSIDER BUY') && rebalanceDue === false) continue
      section = marker === 'TARGET=' ? 'Current target' : marker.startsWith('WOULD EXIT') ? 'EXIT candidate' : 'BUY candidate'
      const payload = targetMatch[2]
      const list = payload.match(/\[([^\]]*)\]/)?.[1] ?? payload
      const symbols = list.replace(/['"]/g, '').split(',').map(x => x.trim()).filter(x => /^[A-Z0-9][A-Z0-9&_-]{0,19}$/i.test(x))
      symbols.forEach(symbol => out.push({ symbol: symbol.toUpperCase(), kind: section, detail: marker === 'TARGET=' ? (rebalanceDue === false ? 'Existing strategy target; rebalance not due; no new entry' : 'Selected strategy target; not a broker order') : 'Paper recommendation only; no broker order was sent' }))
      continue
    }

    if (section === 'Ranked' && line.includes('|') && line.includes('score=')) {
      const p = line.split('|').map(x => x.trim())
      const symbol = p[0].match(/^[A-Z0-9][A-Z0-9&_-]{0,19}$/i)?.[0]
      if (symbol) out.push({ symbol: symbol.toUpperCase(), kind: 'Ranked only', detail: p.slice(1).join(' · ') })
    }
    if (line.includes('RUN COMPLETE')) section = ''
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
  const [signalFilter, setSignalFilter] = useState('all')
  const [rankSearch, setRankSearch] = useState('')
  const [paper, setPaper] = useState<PaperState | null>(null)
  const [paperError, setPaperError] = useState('')
  const current = strategies.find(s => s.id === id) || null
  const load = async (chosen?: string) => {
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
  }
  useEffect(() => { void load('') }, [])
  useEffect(() => {
    let alive = true
    const refreshPaper = async () => {
      try {
        const response = await webClient.get<PaperState>('/nifty500-paper/api/live')
        if (alive) { setPaper(response.data); setPaperError('') }
      } catch {
        if (alive) setPaperError('Paper portfolio status is unavailable. Open the Live Paper dashboard to check it.')
      }
    }
    void refreshPaper()
    const timer = window.setInterval(() => void refreshPaper(), 60000)
    return () => { alive = false; window.clearInterval(timer) }
  }, [])
  useEffect(() => {
    if (!id) return
    let alive = true
    Promise.all([pythonStrategyApi.getStrategyContent(id), pythonStrategyApi.getLogFiles(id)]).then(async ([c,f]) => {
      if (!alive) return
      setCode(c); setFiles(f)
      const latest = f.slice().sort((a,b) => new Date(b.last_modified).getTime() - new Date(a.last_modified).getTime())[0]
      setLogName(latest?.name || '')
      setLog(latest ? await pythonStrategyApi.getLogContent(id, latest.name) : null)
    }).catch(() => { if (alive) setError('Unable to load selected strategy details.') })
    return () => { alive = false }
  }, [id])
  const signals = useMemo(() => parseSignals(log?.content || ''), [log])
  const actionableSignals = useMemo(() => signals.filter(s => s.kind !== 'Ranked only'), [signals])
  const rankedSignals = useMemo(() => signals.filter(s => s.kind === 'Ranked only' && (!rankSearch || s.symbol.toLowerCase().includes(rankSearch.toLowerCase()))), [signals, rankSearch])
  const visibleActionable = useMemo(() => actionableSignals.filter(s => signalFilter === 'all' || s.kind.toLowerCase().startsWith(signalFilter)), [actionableSignals, signalFilter])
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
    {strategies.length === 0 ? <Card><CardContent className="py-10 text-center">No Python strategies found. <Button asChild className="ml-2"><Link to="/python/new">Add strategy</Link></Button></CardContent></Card> : <>
      <div className="flex items-center gap-3"><span className="text-sm font-medium">Strategy</span><Select value={id} onValueChange={setId}><SelectTrigger className="max-w-md"><SelectValue placeholder="Select strategy" /></SelectTrigger><SelectContent>{strategies.map(s => <SelectItem key={s.id} value={s.id}>{s.name}</SelectItem>)}</SelectContent></Select></div>
      {current && <>
        <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
          <Card className={current.status === 'error' ? 'border-rose-500/50 bg-rose-500/5' : current.status === 'running' ? 'border-emerald-500/40 bg-emerald-500/5' : 'border-sky-500/30 bg-sky-500/5'}><CardHeader className="pb-2"><CardDescription>Status</CardDescription><CardTitle className="capitalize">{current.status}</CardTitle></CardHeader><CardContent><Badge className={current.status === 'error' ? 'bg-rose-600 text-white' : current.status === 'running' ? 'bg-emerald-600 text-white' : 'bg-sky-600 text-white'}>{current.status_message || current.status}</Badge></CardContent></Card>
          <Card className={current.is_scheduled ? 'border-emerald-500/30 bg-emerald-500/5' : 'border-amber-500/30 bg-amber-500/5'}><CardHeader className="pb-2"><CardDescription>Schedule</CardDescription><CardTitle>{current.is_scheduled ? 'Scheduled' : 'Not scheduled'}</CardTitle></CardHeader><CardContent className="text-sm text-muted-foreground">{current.schedule_start_time || '—'}{current.schedule_stop_time ? ' – ' + current.schedule_stop_time : ''} · {current.exchange} · {(current.schedule_days || []).join(', ')}</CardContent></Card>
          <Card><CardHeader className="pb-2"><CardDescription>Last started</CardDescription><CardTitle className="text-base">{current.last_started ? new Date(current.last_started).toLocaleString('en-IN') : 'Never'}</CardTitle></CardHeader><CardContent className="text-sm text-muted-foreground">Last stopped: {current.last_stopped ? new Date(current.last_stopped).toLocaleString('en-IN') : '—'}</CardContent></Card>
          <Card><CardHeader className="pb-2"><CardDescription>Latest run</CardDescription><CardTitle className="text-base">{(log?.content || '').includes('RUN COMPLETE') ? 'Completed' : log ? 'Log available' : 'No run log'}</CardTitle></CardHeader><CardContent className="text-sm text-muted-foreground">{log?.last_updated ? new Date(log.last_updated).toLocaleString('en-IN', { timeZone: 'Asia/Kolkata' }) : 'No timestamp'}</CardContent></Card>
        </div>
        <Card className="border-primary/30">
          <CardHeader><div className="flex flex-wrap items-center justify-between gap-2"><div><CardTitle>Paper holdings — BUY status, quantity & P&L</CardTitle><CardDescription>Simulated positions from the NIFTY 500 strategy. No broker orders are placed.</CardDescription></div><Button size="sm" asChild><Link to="/nifty500-paper/live">Open full paper dashboard</Link></Button></div></CardHeader>
          <CardContent>
            {paperError ? <p className="text-sm text-muted-foreground">{paperError}</p> : paper?.status === 'success' && paper.portfolio ? <>
              <div className="mb-3 flex flex-wrap gap-4 text-sm"><span>Cash: <strong>{Number(paper.summary?.cash_balance || 0).toLocaleString('en-IN',{style:'currency',currency:'INR',maximumFractionDigits:0})}</strong></span><span>Portfolio: <strong>{Number(paper.summary?.portfolio_value || 0).toLocaleString('en-IN',{style:'currency',currency:'INR',maximumFractionDigits:0})}</strong></span><span className={Number(paper.summary?.total_pnl || 0) >= 0 ? 'text-emerald-600' : 'text-rose-600'}>Total P&L: <strong>{Number(paper.summary?.total_pnl || 0).toLocaleString('en-IN',{style:'currency',currency:'INR',maximumFractionDigits:2})}</strong></span></div>
              {paper.portfolio.positions.length ? <div className="overflow-x-auto"><table className="w-full text-sm"><thead><tr className="border-b text-left"><th className="py-2">Stock</th><th className="py-2">Status</th><th className="py-2">Qty</th><th className="py-2">Buy price</th><th className="py-2">Latest price</th><th className="py-2">Unrealised P&L</th></tr></thead><tbody>{paper.portfolio.positions.map(pos => { const pnl=(pos.last_price-pos.entry_price)*pos.quantity; return <tr key={pos.symbol} className="border-b"><td className="py-2 font-semibold">{pos.symbol}</td><td className="py-2"><Badge className="bg-emerald-600 text-white">BOUGHT</Badge></td><td className="py-2">{pos.quantity}</td><td className="py-2">₹{pos.entry_price.toFixed(2)}</td><td className="py-2">₹{pos.last_price.toFixed(2)}</td><td className={'py-2 font-semibold '+(pnl>=0?'text-emerald-600':'text-rose-600')}>{pnl.toLocaleString('en-IN',{style:'currency',currency:'INR',maximumFractionDigits:2})}</td></tr> })}</tbody></table></div> : <p className="text-sm text-muted-foreground">Paper portfolio is active but has no open positions.</p>}
            </> : <div className="space-y-2"><p className="text-sm text-muted-foreground">{paper?.message || 'Paper portfolio has not been started yet. Target stocks are recommendations only until you activate paper trading.'}</p><Button size="sm" asChild><Link to="/nifty500-paper/live">Start paper trading / view BUY quantities</Link></Button></div>}
          </CardContent>
        </Card>
        <Card><CardHeader><div className="flex flex-wrap items-center justify-between gap-2"><div><CardTitle className="flex items-center gap-2"><Activity className="h-5 w-5" />Actionable signals</CardTitle><CardDescription>Explicit target, BUY and EXIT messages only. A momentum rank alone is not a BUY.</CardDescription></div><Select value={signalFilter} onValueChange={setSignalFilter}><SelectTrigger className="w-40"><SelectValue /></SelectTrigger><SelectContent><SelectItem value="all">All signals</SelectItem><SelectItem value="buy">BUY only</SelectItem><SelectItem value="exit">EXIT only</SelectItem><SelectItem value="current target">Current targets</SelectItem></SelectContent></Select></div></CardHeader><CardContent>
          {visibleActionable.length ? <div className="overflow-x-auto"><table className="w-full text-sm"><thead><tr className="border-b text-left"><th className="py-2">Symbol</th><th className="py-2">Signal</th><th className="py-2">Details</th></tr></thead><tbody>{visibleActionable.map((s,i)=><tr key={s.kind+s.symbol+i} className="border-b last:border-0 hover:bg-muted/50"><td className="py-3 font-semibold">{s.symbol}</td><td className="py-3"><Badge className={s.kind.includes('BUY') ? 'bg-emerald-600 text-white' : s.kind.includes('EXIT') ? 'bg-rose-600 text-white' : 'bg-sky-600 text-white'}>{s.kind}</Badge></td><td className="py-3 text-muted-foreground">{s.detail}</td></tr>)}</tbody></table></div> : <p className="text-sm text-muted-foreground">This run has not published a new target or explicit BUY/EXIT recommendation. The ranked stocks below are candidates only. This strategy changes its target holdings on its 40-session rebalance rule; ranking changes between rebalances do not automatically create trades.</p>}
        </CardContent></Card>
        <Card><CardHeader><div className="flex flex-wrap items-center justify-between gap-2"><div><CardTitle>Momentum ranking — candidates only</CardTitle><CardDescription>Ranked stocks are candidates, not active BUY signals.</CardDescription></div><div className="relative w-full sm:w-56"><Search className="absolute left-2.5 top-2.5 h-4 w-4 text-muted-foreground" /><Input className="pl-8" placeholder="Search symbol" value={rankSearch} onChange={e => setRankSearch(e.target.value)} /></div></div></CardHeader><CardContent>
          {rankedSignals.length ? <div className="overflow-x-auto"><table className="w-full text-sm"><thead><tr className="border-b text-left"><th className="py-2">Symbol</th><th className="py-2">Group</th><th className="py-2">Metrics</th></tr></thead><tbody>{rankedSignals.map((s,i)=><tr key={s.symbol+i} className="border-b last:border-0"><td className="py-2 font-semibold">{s.symbol}</td><td className="py-2"><Badge variant="outline">Ranked only</Badge></td><td className="py-2 text-muted-foreground">{s.detail}</td></tr>)}</tbody></table></div> : <p className="text-sm text-muted-foreground">No momentum ranking rows found in this log.</p>}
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
