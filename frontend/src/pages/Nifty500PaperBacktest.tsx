import { useEffect, useMemo, useState } from 'react'
import type { FormEvent } from 'react'
import { Activity, ArrowLeft, Play, RefreshCw } from 'lucide-react'
import { Link } from 'react-router'
import { nifty500PaperApi, type Nifty500BacktestJob } from '@/api/nifty500-paper'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'

const money = (value: unknown) => typeof value === 'number'
  ? new Intl.NumberFormat('en-IN', { style: 'currency', currency: 'INR', maximumFractionDigits: 0 }).format(value)
  : String(value ?? '—')
const pct = (value: unknown) => typeof value === 'number' ? `${value.toFixed(2)}%` : String(value ?? '—')
const oneYearAgo = () => {
  const d = new Date()
  d.setFullYear(d.getFullYear() - 1)
  return d.toISOString().slice(0, 10)
}
const today = () => new Date().toISOString().slice(0, 10)

export default function Nifty500PaperBacktest() {
  const [strategy, setStrategy] = useState<'nifty500_swing' | 'kite_algo_bot'>('nifty500_swing')
  const [startDate, setStartDate] = useState(oneYearAgo())
  const [endDate, setEndDate] = useState(today())
  const [capital, setCapital] = useState('100000')
  const [cost, setCost] = useState('10')
  const [jobId, setJobId] = useState('')
  const [job, setJob] = useState<Nifty500BacktestJob | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  useEffect(() => {
    if (!jobId || (job?.status !== 'queued' && job?.status !== 'running')) return
    let active = true
    const poll = async () => {
      try {
        const next = await nifty500PaperApi.getBacktest(jobId)
        if (active) {
          setJob(next)
          if (next.status === 'completed' || next.status === 'failed') setBusy(false)
        }
      } catch {
        if (active) setError('Could not refresh the backtest status. Try Refresh.')
      }
    }
    const timer = window.setInterval(() => void poll(), 2500)
    void poll()
    return () => { active = false; window.clearInterval(timer) }
  }, [jobId, job?.status])

  const curvePoints = useMemo(() => {
    const rows = job?.result?.equity_curve || []
    if (rows.length < 2) return ''
    const values = rows.map(r => r.equity)
    const min = Math.min(...values), max = Math.max(...values)
    const span = max - min || 1
    return values.map((v, i) => `${(i / (values.length - 1)) * 100},${95 - ((v - min) / span) * 85}`).join(' ')
  }, [job])

  const submit = async (event: FormEvent) => {
    event.preventDefault()
    setError(''); setJob(null); setBusy(true)
    try {
      const created = await nifty500PaperApi.startBacktest({
        strategy, start_date: startDate, end_date: endDate,
        starting_capital: Number(capital), cost_bps_per_side: Number(cost),
      })
      setJobId(created.job_id)
      setJob({ id: created.job_id, status: 'queued', progress: 0, message: 'Backtest queued.' })
    } catch (e) {
      setBusy(false)
      setError(e instanceof Error ? e.message : 'Unable to start backtest.')
    }
  }

  const refresh = async () => {
    if (!jobId) return
    try { setJob(await nifty500PaperApi.getBacktest(jobId)); setError('') }
    catch { setError('Unable to refresh this backtest.') }
  }

  const metrics = job?.result?.metrics
  const trades = job?.result?.trades || []
  const positions = job?.result?.open_positions || []

  return <div className="container mx-auto space-y-6 py-6">
    <div className="flex flex-wrap items-center justify-between gap-3">
      <div>
        <Button variant="ghost" size="sm" asChild><Link to="/python"><ArrowLeft className="mr-2 h-4 w-4" />Python Strategies</Link></Button>
        <h1 className="text-2xl font-bold">{strategy === 'nifty500_swing' ? 'NIFTY 500 Swing' : 'Kite Algo Bot'} — Paper Backtest</h1>
        <p className="text-sm text-muted-foreground">Historical simulation only. No broker orders are placed. Choose the strategy you want to test.</p>
      </div>
      <div className="flex items-center gap-2">{strategy === 'nifty500_swing' && <Button size="sm" variant="outline" asChild><Link to="/nifty500-paper/live">Live paper portfolio</Link></Button>}<Badge variant="outline">NSE cash · Paper only</Badge></div>
    </div>

    <Card>
      <CardHeader><CardTitle>Backtest settings</CardTitle><CardDescription>{strategy === 'nifty500_swing' ? 'Signals use completed daily candles; simulated trades enter at the next available session open.' : 'Uses the Kite Algo Bot 10-stock universe and completed 5-minute candles; simulated entries occur at the next bar open. Historical intraday availability depends on your connected broker.'}</CardDescription></CardHeader>
      <CardContent>
        <form onSubmit={submit} className="grid gap-4 sm:grid-cols-2 xl:grid-cols-6">
          <div className="space-y-2"><Label htmlFor="backtest-strategy">Strategy</Label>
            <Select value={strategy} disabled={busy} onValueChange={value => {
              const next = value as 'nifty500_swing' | 'kite_algo_bot'
              setStrategy(next); setJob(null); setJobId('')
              if (next === 'kite_algo_bot') {
                const d = new Date(); d.setDate(d.getDate() - 30)
                setStartDate(d.toISOString().slice(0, 10))
              } else {
                setStartDate(oneYearAgo())
              }
            }}>
              <SelectTrigger id="backtest-strategy"><SelectValue /></SelectTrigger>
              <SelectContent>
                <SelectItem value="nifty500_swing">NIFTY 500 Swing</SelectItem>
                <SelectItem value="kite_algo_bot">Kite Algo Bot — Intraday</SelectItem>
              </SelectContent>
            </Select>
          </div>
          <div className="space-y-2"><Label htmlFor="start-date">Start date</Label><Input id="start-date" type="date" value={startDate} max={endDate} onChange={e => setStartDate(e.target.value)} required /></div>
          <div className="space-y-2"><Label htmlFor="end-date">End date</Label><Input id="end-date" type="date" value={endDate} min={startDate} max={today()} onChange={e => setEndDate(e.target.value)} required /></div>
          <div className="space-y-2"><Label htmlFor="capital">Starting capital (₹)</Label><Input id="capital" type="number" min="1000" max="100000000" step="1000" value={capital} onChange={e => setCapital(e.target.value)} required /></div>
          <div className="space-y-2"><Label htmlFor="cost">Estimated cost (bps / side)</Label><Input id="cost" type="number" min="0" max="500" step="1" value={cost} onChange={e => setCost(e.target.value)} required /></div>
          <div className="flex items-end"><Button type="submit" className="w-full" disabled={busy || !startDate || !endDate}><Play className="mr-2 h-4 w-4" />{busy ? 'Running…' : 'Run backtest'}</Button></div>
        </form>
        <p className="mt-3 text-xs text-muted-foreground">{strategy === 'nifty500_swing' ? 'Cost is an editable estimate, not a broker tariff. Uses the current NIFTY 500 constituent list; historical constituent changes are not modelled.' : 'Kite Algo Bot tests RELIANCE, HDFCBANK, ICICIBANK, INFY, TCS, SBIN, AXISBANK, KOTAKBANK, LT and BHARTIARTL. The default range is 30 days because 5-minute history may be limited by broker retention. Cost is an editable estimate, not a broker tariff.'}</p>
      </CardContent>
    </Card>

    {error && <div role="alert" className="rounded border border-destructive/40 p-3 text-sm text-destructive">{error}</div>}
    {job && <Card>
      <CardHeader>
        <div className="flex items-center justify-between gap-2"><CardTitle className="text-base">Backtest progress</CardTitle><Button size="sm" variant="outline" onClick={() => void refresh()}><RefreshCw className="mr-2 h-4 w-4" />Refresh</Button></div>
        <CardDescription>{job.message}</CardDescription>
      </CardHeader>
      <CardContent>
        <div className="h-2 overflow-hidden rounded bg-muted"><div className="h-full bg-primary transition-all" style={{ width: `${job.progress || 0}%` }} /></div>
        <div className="mt-2 flex justify-between text-xs text-muted-foreground"><span className="capitalize">{job.status}</span><span>{job.progress || 0}%</span></div>
        {job.status === 'failed' && <p className="mt-3 text-sm text-destructive">{job.message}</p>}
      </CardContent>
    </Card>}

    {metrics && <div className="space-y-5">
      <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
        {[
          ['Ending equity', money(metrics.ending_equity)],
          ['Net P&L', money(metrics.net_pnl)],
          ['Return', pct(metrics.return_pct)],
          ['CAGR', pct(metrics.cagr_pct)],
          ['Max drawdown', pct(metrics.max_drawdown_pct)],
          ['Win rate', pct(metrics.win_rate_pct)],
          ['Profit factor', String(metrics.profit_factor ?? '—')],
          ['Closed trades', String(metrics.closed_trades ?? 0)],
        ].map(([label, value]) => <Card key={label}><CardHeader className="pb-2"><CardDescription>{label}</CardDescription><CardTitle className="text-xl">{value}</CardTitle></CardHeader></Card>)}
      </div>

      <Card><CardHeader><CardTitle className="flex items-center gap-2"><Activity className="h-5 w-5" />Equity curve</CardTitle><CardDescription>Daily portfolio value, including marked-to-market open positions.</CardDescription></CardHeader>
        <CardContent>{curvePoints ? <svg viewBox="0 0 100 100" role="img" aria-label="Backtest equity curve" className="h-56 w-full overflow-visible"><polyline points={curvePoints} fill="none" stroke="currentColor" strokeWidth="1.5" vectorEffect="non-scaling-stroke" /></svg> : <p className="text-sm text-muted-foreground">Not enough equity points to plot.</p>}</CardContent>
      </Card>

      <Card><CardHeader><CardTitle>Closed trade ledger</CardTitle><CardDescription>{trades.length} completed simulated trades. Charges are estimates.</CardDescription></CardHeader><CardContent>
        <div className="overflow-x-auto"><table className="w-full text-sm"><thead><tr className="border-b text-left"><th className="p-2">Symbol</th><th className="p-2">Entry</th><th className="p-2">Exit</th><th className="p-2">Qty</th><th className="p-2">Entry price</th><th className="p-2">Exit price</th><th className="p-2">Net P&L</th></tr></thead>
          <tbody>{trades.map((t, i) => <tr key={`${t.symbol}-${t.entry_date}-${i}`} className="border-b"><td className="p-2 font-medium">{t.symbol}</td><td className="p-2">{t.entry_date}</td><td className="p-2">{t.exit_date}</td><td className="p-2">{t.quantity}</td><td className="p-2">{money(t.entry_price)}</td><td className="p-2">{money(t.exit_price)}</td><td className="p-2">{money(t.net_pnl)}</td></tr>)}</tbody>
        </table></div>
        {!trades.length && <p className="py-4 text-sm text-muted-foreground">No closed trades in this date range.</p>}
      </CardContent></Card>

      <Card><CardHeader><CardTitle>Open simulated positions</CardTitle></CardHeader><CardContent>
        <div className="overflow-x-auto"><table className="w-full text-sm"><thead><tr className="border-b text-left"><th className="p-2">Symbol</th><th className="p-2">Entry date</th><th className="p-2">Qty</th><th className="p-2">Entry</th><th className="p-2">Latest close</th><th className="p-2">Unrealised net P&L</th></tr></thead>
          <tbody>{positions.map((p, i) => <tr key={`${p.symbol}-${i}`} className="border-b"><td className="p-2 font-medium">{p.symbol}</td><td className="p-2">{p.entry_date}</td><td className="p-2">{p.quantity}</td><td className="p-2">{money(p.entry_price)}</td><td className="p-2">{money(p.last_price)}</td><td className="p-2">{money(p.unrealised_net_pnl)}</td></tr>)}</tbody>
        </table></div>
        {!positions.length && <p className="py-4 text-sm text-muted-foreground">No open positions at the end of this backtest.</p>}
      </CardContent></Card>
      <p className="text-xs text-muted-foreground">Data coverage: {job?.result?.data_quality?.histories_loaded ?? '—'} / {job?.result?.data_quality?.universe_size ?? '—'} symbols ({job?.result?.data_quality?.coverage_pct ?? '—'}%). {strategy === 'nifty500_swing' ? 'Model assumptions: next-session-open execution, five positions, maximum two per industry, 40-session rebalance, no leverage and no F&O.' : 'Model assumptions: 5-minute candles, next-bar-open simulated entries, up to four positions, 0.5% risk budget per trade, stop/target/time exits, no leverage and no F&O.'}</p>
    </div>}
  </div>
}
