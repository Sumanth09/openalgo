import { useCallback, useEffect, useState } from 'react'
import { Activity, ArrowLeft, RefreshCw, ShieldCheck, Search, TrendingUp, TrendingDown } from 'lucide-react'
import { Link } from 'react-router'
import { webClient } from '@/api/client'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'

type Position = {
  symbol: string; quantity: number; entry_time: string; entry_price: number
  last_price: number; industry?: string
}
type Trade = {
  symbol: string; side: string; quantity: number; entry_time: string
  exit_time?: string; entry_price: number; exit_price?: number; net_pnl?: number
}
type Portfolio = {
  capital: number; cash_balance: number; positions: Position[]; trades: Trade[]
  target_symbols: string[]; last_refresh?: string; last_rebalance_at?: string
  created_at?: string; cost_bps_per_side?: number
}
type Summary = {
  capital: number; cash_balance: number; invested_cost: number; market_value: number
  portfolio_value: number; realised_pnl: number; unrealised_pnl: number
  total_pnl: number; return_pct: number
}
type LiveResponse = {
  status: string; portfolio?: Portfolio; summary?: Summary
  target_symbols?: string[]; message?: string; warning?: string; error?: string
}
const money = (v: number | undefined) => typeof v === 'number'
  ? new Intl.NumberFormat('en-IN', { style: 'currency', currency: 'INR', maximumFractionDigits: 2 }).format(v)
  : '—'
const dateTime = (v?: string) => v ? new Date(v).toLocaleString('en-IN', { timeZone: 'Asia/Kolkata' }) : '—'

export default function Nifty500PaperLive() {
  const [portfolio, setPortfolio] = useState<Portfolio | null>(null)
  const [summary, setSummary] = useState<Summary | null>(null)
  const [capital, setCapital] = useState('100000')
  const [targets, setTargets] = useState<string[]>([])
  const [notStarted, setNotStarted] = useState(false)
  const [busy, setBusy] = useState(false)
  const [savingCapital, setSavingCapital] = useState(false)
  const [error, setError] = useState('')
  const [warning, setWarning] = useState('')
  const [positionSearch, setPositionSearch] = useState('')
  const [tradeFilter, setTradeFilter] = useState('ALL')

  const apply = useCallback((data: LiveResponse) => {
    if (data.portfolio) {
      setPortfolio(data.portfolio)
      setSummary(data.summary || null)
      setCapital(String(data.portfolio.capital))
      setNotStarted(false)
    }
    if (data.target_symbols) setTargets(data.target_symbols)
    if (data.status === 'not_started') setNotStarted(true)
    setWarning(data.warning || '')
  }, [])

  const load = useCallback(async (refreshPrices = false) => {
    try {
      const initial = await webClient.get<LiveResponse>('/nifty500-paper/api/live')
      apply(initial.data)
      if (refreshPrices && initial.data.status !== 'not_started') {
        const updated = await webClient.post<LiveResponse>('/nifty500-paper/api/live/refresh')
        apply(updated.data)
      }
      setError('')
    } catch (e) {
      const err = e as { response?: { data?: { error?: string } }; message?: string }
      setError(err.response?.data?.error || err.message || 'Unable to load the paper portfolio.')
    }
  }, [apply])

  useEffect(() => {
    void load(true)
    const timer = window.setInterval(() => void load(true), 60000)
    return () => window.clearInterval(timer)
  }, [load])

  const refreshNow = async () => {
    setBusy(true)
    await load(true)
    setBusy(false)
  }

  const activate = async () => {
    setBusy(true); setError('')
    try {
      const response = await webClient.post<LiveResponse>('/nifty500-paper/api/live/activate', { capital: Number(capital) })
      apply(response.data)
    } catch (e) {
      const err = e as { response?: { data?: { error?: string } }; message?: string }
      setError(err.response?.data?.error || err.message || 'Could not start the paper portfolio.')
    } finally { setBusy(false) }
  }

  const saveCapital = async () => {
    setSavingCapital(true); setError('')
    try {
      const response = await webClient.put<LiveResponse>('/nifty500-paper/api/live/capital', { capital: Number(capital) })
      apply(response.data)
    } catch (e) {
      const err = e as { response?: { data?: { error?: string } }; message?: string }
      setError(err.response?.data?.error || err.message || 'Could not update capital.')
    } finally { setSavingCapital(false) }
  }

  const pnlClass = (v: number) => v > 0 ? 'text-emerald-700 dark:text-emerald-400' : v < 0 ? 'text-rose-700 dark:text-rose-400' : ''
  const visiblePositions = (portfolio?.positions || []).filter(p => p.symbol.toLowerCase().includes(positionSearch.toLowerCase()))
  const visibleTrades = (portfolio?.trades || []).filter(t => tradeFilter === 'ALL' || t.side === tradeFilter)

  return <div className="container mx-auto space-y-6 py-6">
    <div className="flex flex-wrap items-center justify-between gap-3">
      <div>
        <Button variant="ghost" size="sm" asChild><Link to="/nifty500-paper"><ArrowLeft className="mr-2 h-4 w-4" />Backtest</Link></Button>
        <h1 className="text-2xl font-bold">NIFTY 500 Swing — Live Paper Trading</h1>
        <p className="text-sm text-muted-foreground">Tracks the hosted strategy's actual target changes using live quotes. Simulated trades only.</p>
      </div>
      <div className="flex gap-2"><Badge variant="outline">NSE cash</Badge><Badge><ShieldCheck className="mr-1 h-3 w-3" />No broker orders</Badge></div>
    </div>

    {error && <div role="alert" className="rounded border border-destructive/40 p-3 text-sm text-destructive">{error}</div>}
    {warning && <div role="status" className="rounded border p-3 text-sm text-muted-foreground">{warning}</div>}

    {notStarted ? <Card>
      <CardHeader><CardTitle>Start paper portfolio</CardTitle><CardDescription>
        The first simulated BUYs will use the latest target list in your NIFTY 500 strategy log and current NSE quotes. No historical fills are fabricated.
      </CardDescription></CardHeader>
      <CardContent className="space-y-4">
        {targets.length > 0 ? <div className="flex flex-wrap gap-2">{targets.map(s => <Badge key={s} variant="secondary">{s}</Badge>)}</div>
          : <p className="text-sm text-muted-foreground">No current target list detected yet. Run the NIFTY 500 Python strategy once, then refresh this page.</p>}
        <div className="max-w-xs space-y-2"><Label htmlFor="initial-capital">Paper capital (₹)</Label><Input id="initial-capital" type="number" min="1000" max="100000000" step="1000" value={capital} onChange={e => setCapital(e.target.value)} /></div>
        <Button onClick={() => void activate()} disabled={busy || targets.length === 0 || Number(capital) < 1000}><Activity className="mr-2 h-4 w-4" />{busy ? 'Starting…' : 'Start paper portfolio'}</Button>
      </CardContent>
    </Card> : portfolio && summary ? <>
      <Card>
        <CardHeader><div className="flex flex-wrap items-center justify-between gap-2"><div><CardTitle>Portfolio overview</CardTitle><CardDescription>Last refreshed: {dateTime(portfolio.last_refresh)}</CardDescription></div><Button variant="outline" size="sm" onClick={() => void refreshNow()} disabled={busy}><RefreshCw className="mr-2 h-4 w-4" />Refresh prices</Button></div></CardHeader>
        <CardContent className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
          {[
            ['Portfolio value', money(summary.portfolio_value)],
            ['Total P&L', money(summary.total_pnl)],
            ['Realised P&L', money(summary.realised_pnl)],
            ['Unrealised P&L', money(summary.unrealised_pnl)],
            ['Cash balance', money(summary.cash_balance)],
            ['Invested cost', money(summary.invested_cost)],
            ['Market value', money(summary.market_value)],
            ['Return', summary.return_pct.toFixed(2) + '%'],
          ].map(([label, value]) => <div key={label} className={'rounded-xl border p-4 shadow-sm ' + (label.includes('P&L') || label === 'Return' ? (summary.total_pnl >= 0 ? 'border-emerald-500/30 bg-emerald-500/5' : 'border-rose-500/30 bg-rose-500/5') : 'bg-card')}><div className="text-xs font-medium text-muted-foreground">{label}</div><div className={'mt-2 flex items-center gap-2 text-xl font-bold tabular-nums ' + (label.includes('P&L') || label === 'Return' ? pnlClass(label === 'Realised P&L' ? summary.realised_pnl : label === 'Unrealised P&L' ? summary.unrealised_pnl : summary.total_pnl) : '')}>{label === 'Total P&L' && (summary.total_pnl >= 0 ? <TrendingUp className="h-4 w-4" /> : <TrendingDown className="h-4 w-4" />)}{value}</div></div>)}
        </CardContent>
      </Card>

      <Card><CardHeader><CardTitle>Capital allocation</CardTitle><CardDescription>New entries use one-fifth of the capital. Existing positions keep their actual quantities and entry prices.</CardDescription></CardHeader>
        <CardContent className="flex flex-wrap items-end gap-3"><div className="w-full max-w-xs space-y-2"><Label htmlFor="paper-capital">Total capital (₹)</Label><Input id="paper-capital" type="number" min="1000" max="100000000" step="1000" value={capital} onChange={e => setCapital(e.target.value)} /></div><Button variant="outline" onClick={() => void saveCapital()} disabled={savingCapital || Number(capital) < 1000}>{savingCapital ? 'Saving…' : 'Update capital'}</Button><span className="text-xs text-muted-foreground">Estimated charges: {portfolio.cost_bps_per_side ?? 10} bps per side.</span></CardContent>
      </Card>

      <Card><CardHeader><div className="flex flex-wrap items-center justify-between gap-2"><div><CardTitle>Open positions ({portfolio.positions.length}/5)</CardTitle><CardDescription>Prices and P&L refresh automatically every minute while this page is open.</CardDescription></div><div className="relative w-full sm:w-56"><Search className="absolute left-2.5 top-2.5 h-4 w-4 text-muted-foreground" /><Input className="pl-8" placeholder="Find a stock" value={positionSearch} onChange={e => setPositionSearch(e.target.value)} /></div></div></CardHeader><CardContent>
        <div className="overflow-x-auto"><table className="w-full text-sm"><thead><tr className="border-b text-left"><th className="p-2">Stock</th><th className="p-2">BUY time</th><th className="p-2">Qty</th><th className="p-2">Buy price</th><th className="p-2">Latest price</th><th className="p-2">P&L</th><th className="p-2">P&L %</th></tr></thead><tbody>
          {visiblePositions.map(p => { const pnl = (p.last_price - p.entry_price) * p.quantity; const pct = p.entry_price ? (p.last_price / p.entry_price - 1) * 100 : 0; return <tr key={p.symbol} className={'border-b hover:bg-muted/50 ' + ((p.last_price - p.entry_price) * p.quantity >= 0 ? 'bg-emerald-500/[0.025]' : 'bg-rose-500/[0.025]')}><td className="p-2 font-semibold">{p.symbol}</td><td className="p-2">{dateTime(p.entry_time)}</td><td className="p-2">{p.quantity}</td><td className="p-2">{money(p.entry_price)}</td><td className="p-2">{money(p.last_price)}</td><td className={'p-2 font-semibold ' + pnlClass(pnl)}>{money(pnl)}</td><td className={'p-2 ' + pnlClass(pct)}>{pct.toFixed(2)}%</td></tr>})}
        </tbody></table></div>
        {!portfolio.positions.length && <p className="py-4 text-sm text-muted-foreground">No open positions.</p>}
      </CardContent></Card>

      <Card><CardHeader><CardTitle>Current strategy targets</CardTitle><CardDescription>Positions are changed only when the strategy publishes a different target list.</CardDescription></CardHeader><CardContent className="flex flex-wrap gap-2">{portfolio.target_symbols.map(s => <Badge key={s} variant="secondary">{s}</Badge>)}</CardContent></Card>

      <Card><CardHeader><div className="flex flex-wrap items-center justify-between gap-2"><div><CardTitle>Paper trade ledger</CardTitle><CardDescription>{portfolio.trades.length} simulated BUY/SELL events. No orders were sent to your broker.</CardDescription></div><div className="flex gap-1"><Button size="sm" variant={tradeFilter === 'ALL' ? 'default' : 'outline'} onClick={() => setTradeFilter('ALL')}>All</Button><Button size="sm" variant={tradeFilter === 'BUY' ? 'default' : 'outline'} onClick={() => setTradeFilter('BUY')}>Buys</Button><Button size="sm" variant={tradeFilter === 'SELL' ? 'default' : 'outline'} onClick={() => setTradeFilter('SELL')}>Sells</Button></div></div></CardHeader><CardContent>
        <div className="overflow-x-auto"><table className="w-full text-sm"><thead><tr className="border-b text-left"><th className="p-2">Action</th><th className="p-2">Stock</th><th className="p-2">Time</th><th className="p-2">Qty</th><th className="p-2">Entry</th><th className="p-2">Exit</th><th className="p-2">Net P&L</th></tr></thead><tbody>
          {visibleTrades.slice().reverse().map((t,i) => <tr key={t.symbol + t.side + t.entry_time + i} className="border-b"><td className="p-2"><Badge className={t.side === 'BUY' ? 'bg-emerald-600 text-white' : 'bg-rose-600 text-white'}>{t.side}</Badge></td><td className="p-2 font-medium">{t.symbol}</td><td className="p-2">{dateTime(t.exit_time || t.entry_time)}</td><td className="p-2">{t.quantity}</td><td className="p-2">{money(t.entry_price)}</td><td className="p-2">{money(t.exit_price)}</td><td className={'p-2 ' + pnlClass(t.net_pnl || 0)}>{t.net_pnl === undefined ? '—' : money(t.net_pnl)}</td></tr>)}
        </tbody></table></div>
        {!portfolio.trades.length && <p className="py-4 text-sm text-muted-foreground">No simulated trades recorded yet.</p>}
      </CardContent></Card>
    </> : <Card><CardContent className="py-8 text-sm text-muted-foreground">Loading paper portfolio…</CardContent></Card>}
  </div>
}
