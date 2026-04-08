import { useState, useEffect, useCallback } from 'react'
import { api } from '../utils/api'
import type { BacktestRun } from '../utils/api'

function pct(v: number) {
  return `${(v * 100).toFixed(1)}%`
}
function dollar(v: number) {
  return `${v >= 0 ? '+' : ''}$${v.toFixed(2)}`
}
function fmt(v: number | null | undefined, decimals = 3) {
  if (v == null) return '—'
  return v.toFixed(decimals)
}

function StatusBadge({ status }: { status: BacktestRun['status'] }) {
  const colors: Record<string, string> = {
    queued: 'text-yellow-400',
    running: 'text-blue-400 animate-pulse',
    complete: 'text-green-400',
    failed: 'text-red-400',
  }
  return <span className={`text-xs font-mono uppercase ${colors[status] ?? 'text-gray-400'}`}>{status}</span>
}

function SummaryRow({ run }: { run: BacktestRun }) {
  const s = run.summary
  if (!s) return null
  return (
    <div className="grid grid-cols-7 gap-2 text-xs text-gray-300 font-mono py-1 border-b border-warroom-border">
      <span className="text-warroom-accent">{s.strategy}</span>
      <span>{s.days}d</span>
      <span>{s.total_trades}</span>
      <span className={s.win_rate >= 0.55 ? 'text-green-400' : 'text-red-400'}>{pct(s.win_rate)}</span>
      <span className={s.roi >= 0 ? 'text-green-400' : 'text-red-400'}>{pct(s.roi)}</span>
      <span className={s.total_pnl >= 0 ? 'text-green-400' : 'text-red-400'}>{dollar(s.total_pnl)}</span>
      <span className="text-gray-400">{fmt(s.sharpe)}</span>
    </div>
  )
}

export default function BacktestPanel() {
  const [strategies, setStrategies] = useState<string[]>([])
  const [runs, setRuns] = useState<BacktestRun[]>([])
  const [tab, setTab] = useState<'run' | 'history' | 'compare'>('run')

  // Run form
  const [strategy, setStrategy] = useState('fixed')
  const [days, setDays] = useState(90)
  const [capital, setCapital] = useState(1000)
  const [submitting, setSubmitting] = useState(false)

  // Compare form
  const [stratA, setStratA] = useState('fixed')
  const [stratB, setStratB] = useState('edge_only')
  const [cmpDays, setCmpDays] = useState(90)
  const [cmpCapital, setCmpCapital] = useState(1000)
  const [comparing, setComparing] = useState(false)
  const [compareResult, setCompareResult] = useState<{ a: BacktestRun | null; b: BacktestRun | null } | null>(null)

  const [pollInterval, setPollInterval] = useState<ReturnType<typeof setInterval> | null>(null)

  const loadRuns = useCallback(async () => {
    try {
      const r = await api.listBacktestRuns()
      setRuns(r)
    } catch { /* ignore */ }
  }, [])

  useEffect(() => {
    api.getBacktestStrategies().then(setStrategies).catch(() => {})
    loadRuns()
  }, [loadRuns])

  // Poll for running jobs
  useEffect(() => {
    const hasActive = runs.some(r => r.status === 'queued' || r.status === 'running')
    if (hasActive && !pollInterval) {
      const id = setInterval(loadRuns, 3000)
      setPollInterval(id)
    } else if (!hasActive && pollInterval) {
      clearInterval(pollInterval)
      setPollInterval(null)
    }
    return () => {}
  }, [runs, pollInterval, loadRuns])

  const handleRun = async () => {
    setSubmitting(true)
    try {
      await api.startBacktestRun(strategy, days, capital)
      await loadRuns()
      setTab('history')
    } catch (e) {
      alert(`Failed to start backtest: ${e}`)
    } finally {
      setSubmitting(false)
    }
  }

  const handleCompare = async () => {
    setComparing(true)
    setCompareResult(null)
    try {
      const res = await api.compareBacktestRuns(stratA, stratB, cmpDays, cmpCapital)
      // Poll until both complete
      const poll = async (): Promise<void> => {
        const [a, b] = await Promise.all([
          api.getBacktestRun(res.run_id_a),
          api.getBacktestRun(res.run_id_b),
        ])
        if (a.status === 'complete' || a.status === 'failed') {
          if (b.status === 'complete' || b.status === 'failed') {
            setCompareResult({ a, b })
            setComparing(false)
            loadRuns()
            return
          }
        }
        setTimeout(poll, 3000)
      }
      poll()
    } catch (e) {
      alert(`Compare failed: ${e}`)
      setComparing(false)
    }
  }

  const tabs = [
    { key: 'run', label: 'Run' },
    { key: 'history', label: `History (${runs.length})` },
    { key: 'compare', label: 'Compare' },
  ] as const

  return (
    <div className="space-y-4">
      <h2 className="text-lg font-bold text-warroom-accent">Backtest Engine</h2>

      {/* Tab bar */}
      <div className="flex gap-1 border-b border-warroom-border pb-2">
        {tabs.map(t => (
          <button
            key={t.key}
            onClick={() => setTab(t.key)}
            className={`px-4 py-1.5 rounded text-sm font-medium transition-colors ${
              tab === t.key
                ? 'bg-warroom-accent text-white'
                : 'text-gray-400 hover:text-white hover:bg-gray-800'
            }`}
          >
            {t.label}
          </button>
        ))}
      </div>

      {/* Run tab */}
      {tab === 'run' && (
        <div className="bg-warroom-panel rounded-lg p-4 space-y-4 max-w-md">
          <div className="space-y-3">
            <div>
              <label className="text-xs text-gray-400 block mb-1">Strategy</label>
              <select
                value={strategy}
                onChange={e => setStrategy(e.target.value)}
                className="w-full bg-gray-800 text-white rounded px-3 py-2 text-sm border border-warroom-border"
              >
                {strategies.map(s => (
                  <option key={s} value={s}>{s}</option>
                ))}
              </select>
            </div>
            <div>
              <label className="text-xs text-gray-400 block mb-1">Days of data</label>
              <input
                type="number"
                min={7}
                max={365}
                value={days}
                onChange={e => setDays(Number(e.target.value))}
                className="w-full bg-gray-800 text-white rounded px-3 py-2 text-sm border border-warroom-border"
              />
            </div>
            <div>
              <label className="text-xs text-gray-400 block mb-1">Starting capital ($)</label>
              <input
                type="number"
                min={100}
                max={100000}
                value={capital}
                onChange={e => setCapital(Number(e.target.value))}
                className="w-full bg-gray-800 text-white rounded px-3 py-2 text-sm border border-warroom-border"
              />
            </div>
          </div>
          <button
            onClick={handleRun}
            disabled={submitting}
            className="w-full bg-warroom-accent hover:bg-blue-600 disabled:opacity-50 text-white font-medium py-2 rounded text-sm transition-colors"
          >
            {submitting ? 'Queuing...' : 'Run Backtest'}
          </button>
          <p className="text-xs text-gray-500">Runs in background. Check History tab for results.</p>
        </div>
      )}

      {/* History tab */}
      {tab === 'history' && (
        <div className="bg-warroom-panel rounded-lg p-4">
          {runs.length === 0 ? (
            <p className="text-gray-500 text-sm">No backtest runs yet. Use the Run tab to start one.</p>
          ) : (
            <div className="space-y-1">
              {/* Header */}
              <div className="grid grid-cols-7 gap-2 text-xs text-gray-500 uppercase font-mono pb-1 border-b border-warroom-border">
                <span>Strategy</span>
                <span>Days</span>
                <span>Trades</span>
                <span>Win Rate</span>
                <span>ROI</span>
                <span>P&L</span>
                <span>Sharpe</span>
              </div>
              {runs.map(run => (
                <div key={run.run_id}>
                  {run.status === 'complete' ? (
                    <SummaryRow run={run} />
                  ) : (
                    <div className="flex items-center gap-3 py-1 border-b border-warroom-border text-xs text-gray-400">
                      <span className="text-warroom-accent font-mono">{run.strategy}</span>
                      <span>{run.days}d</span>
                      <StatusBadge status={run.status} />
                      {run.error && <span className="text-red-400">{run.error}</span>}
                    </div>
                  )}
                </div>
              ))}
            </div>
          )}
          <button
            onClick={loadRuns}
            className="mt-3 text-xs text-gray-500 hover:text-white"
          >
            Refresh
          </button>
        </div>
      )}

      {/* Compare tab */}
      {tab === 'compare' && (
        <div className="space-y-4">
          <div className="bg-warroom-panel rounded-lg p-4 max-w-lg">
            <div className="grid grid-cols-2 gap-4">
              <div>
                <label className="text-xs text-gray-400 block mb-1">Strategy A</label>
                <select
                  value={stratA}
                  onChange={e => setStratA(e.target.value)}
                  className="w-full bg-gray-800 text-white rounded px-3 py-2 text-sm border border-warroom-border"
                >
                  {strategies.map(s => <option key={s} value={s}>{s}</option>)}
                </select>
              </div>
              <div>
                <label className="text-xs text-gray-400 block mb-1">Strategy B</label>
                <select
                  value={stratB}
                  onChange={e => setStratB(e.target.value)}
                  className="w-full bg-gray-800 text-white rounded px-3 py-2 text-sm border border-warroom-border"
                >
                  {strategies.map(s => <option key={s} value={s}>{s}</option>)}
                </select>
              </div>
              <div>
                <label className="text-xs text-gray-400 block mb-1">Days</label>
                <input
                  type="number" min={7} max={365} value={cmpDays}
                  onChange={e => setCmpDays(Number(e.target.value))}
                  className="w-full bg-gray-800 text-white rounded px-3 py-2 text-sm border border-warroom-border"
                />
              </div>
              <div>
                <label className="text-xs text-gray-400 block mb-1">Capital ($)</label>
                <input
                  type="number" min={100} max={100000} value={cmpCapital}
                  onChange={e => setCmpCapital(Number(e.target.value))}
                  className="w-full bg-gray-800 text-white rounded px-3 py-2 text-sm border border-warroom-border"
                />
              </div>
            </div>
            <button
              onClick={handleCompare}
              disabled={comparing || stratA === stratB}
              className="mt-4 w-full bg-warroom-accent hover:bg-blue-600 disabled:opacity-50 text-white font-medium py-2 rounded text-sm transition-colors"
            >
              {comparing ? 'Running comparison...' : 'Compare Strategies'}
            </button>
            {stratA === stratB && (
              <p className="text-xs text-yellow-400 mt-1">Select two different strategies.</p>
            )}
          </div>

          {comparing && (
            <p className="text-sm text-blue-400 animate-pulse">Running backtests in parallel...</p>
          )}

          {compareResult && (
            <div className="bg-warroom-panel rounded-lg p-4">
              <h3 className="text-sm font-bold text-white mb-3">Comparison Results</h3>
              <div className="grid grid-cols-4 gap-2 text-xs font-mono">
                <div className="text-gray-500">Metric</div>
                <div className="text-warroom-accent">{stratA}</div>
                <div className="text-yellow-400">{stratB}</div>
                <div className="text-gray-500">Delta (B−A)</div>
                {compareResult.a?.summary && compareResult.b?.summary ? (() => {
                  const a = compareResult.a.summary!
                  const b = compareResult.b.summary!
                  const rows = [
                    { label: 'Trades', va: a.total_trades, vb: b.total_trades, format: (v: number) => v.toString() },
                    { label: 'Win Rate', va: a.win_rate, vb: b.win_rate, format: pct },
                    { label: 'ROI', va: a.roi, vb: b.roi, format: pct },
                    { label: 'P&L', va: a.total_pnl, vb: b.total_pnl, format: dollar },
                    { label: 'Sharpe', va: a.sharpe, vb: b.sharpe, format: (v: number) => v.toFixed(3) },
                    { label: 'Max DD', va: a.max_drawdown, vb: b.max_drawdown, format: pct },
                    { label: 'Profit F', va: a.profit_factor, vb: b.profit_factor, format: (v: number) => v.toFixed(2) },
                  ]
                  return rows.map(row => {
                    const delta = row.vb - row.va
                    const deltaColor = delta > 0 ? 'text-green-400' : delta < 0 ? 'text-red-400' : 'text-gray-400'
                    return (
                      <>
                        <div key={`${row.label}-label`} className="text-gray-400 border-t border-warroom-border py-1">{row.label}</div>
                        <div key={`${row.label}-a`} className="border-t border-warroom-border py-1">{row.format(row.va)}</div>
                        <div key={`${row.label}-b`} className="border-t border-warroom-border py-1">{row.format(row.vb)}</div>
                        <div key={`${row.label}-d`} className={`border-t border-warroom-border py-1 ${deltaColor}`}>
                          {delta > 0 ? '+' : ''}{row.format(delta)}
                        </div>
                      </>
                    )
                  })
                })() : (
                  <div className="col-span-4 text-red-400">
                    {compareResult.a?.error || compareResult.b?.error || 'Run failed'}
                  </div>
                )}
              </div>
            </div>
          )}
        </div>
      )}
    </div>
  )
}
