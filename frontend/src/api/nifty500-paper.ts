import { webClient } from './client'

export interface Nifty500BacktestJob {
  id: string
  status: 'queued' | 'running' | 'completed' | 'failed'
  progress: number
  message: string
  result?: {
    metrics: Record<string, number | string>
    trades: Array<Record<string, string | number>>
    open_positions: Array<Record<string, string | number>>
    equity_curve: Array<{ date: string; cash: number; market_value: number; equity: number }>
    assumptions: Record<string, string | number | boolean>
    data_quality: { universe_size: number; histories_loaded: number; coverage_pct: number; symbols_missing_history: string[] }
  }
}

export const nifty500PaperApi = {
  startBacktest: async (input: { strategy: "nifty500_swing" | "kite_algo_bot"; start_date: string; end_date: string; starting_capital: number; cost_bps_per_side: number }) => {
    const response = await webClient.post<{ job_id: string; status: string }>('/nifty500-paper/api/backtests', input)
    return response.data
  },
  getBacktest: async (jobId: string) => {
    const response = await webClient.get<Nifty500BacktestJob>(`/nifty500-paper/api/backtests/${jobId}`)
    return response.data
  },
}
