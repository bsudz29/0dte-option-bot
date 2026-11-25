import {useEffect, useRef, useState} from 'react';
import type {Trade} from './types';

type Page = {items: {id: string; payload: Trade}[]; total: number; limit: number;
  cursor: string; next_cursor: string | null};
const dollars = (value: number) => new Intl.NumberFormat('en-US', {style:'currency', currency:'USD'}).format(value);
const date = new Intl.DateTimeFormat('en-US', {timeZone:'America/New_York', month:'short', day:'numeric',
  year:'numeric', hour:'numeric', minute:'2-digit', second:'2-digit'});

export function TradeJournal({revision}: {revision: string}) {
  const [page, setPage] = useState<Page | null>(null), [loading, setLoading] = useState(true);
  const [error, setError] = useState(''), [epoch, setEpoch] = useState(0), [index, setIndex] = useState(0);
  const [cursors, setCursors] = useState<(string | null)[]>([null]), [changed, setChanged] = useState(false);
  const firstCursor = useRef<string | null>(null), lastRevision = useRef(revision);
  const cursor = cursors[index] ?? null;
  function refresh() {
    firstCursor.current = null; setCursors([null]); setIndex(0); setChanged(false); setEpoch(value => value + 1);
  }
  useEffect(() => {
    if (revision === lastRevision.current) return;
    lastRevision.current = revision;
    if (index === 0) refresh(); else setChanged(true);
  }, [revision, index]);
  useEffect(() => {
    const controller = new AbortController(); let canceled = false;
    setLoading(true); setError('');
    const timeout = setTimeout(() => controller.abort(), 10000);
    const selected = index === 0 ? firstCursor.current : cursor;
    const query = selected ? '&cursor=' + encodeURIComponent(selected) : '';
    void fetch('/api/journal?limit=50' + query, {credentials:'same-origin', signal:controller.signal})
      .then(async response => {
        if (!response.ok) throw new Error('Journal unavailable (' + response.status + ')');
        return await response.json() as Page;
      }).then(value => {
        if (canceled) return;
        if (index === 0) firstCursor.current = value.cursor;
        setPage(value);
      }).catch(error => {if (!canceled) setError(error.name === 'AbortError' ? 'Journal request timed out' : error.message);})
      .finally(() => {clearTimeout(timeout); if (!canceled) setLoading(false);});
    return () => {canceled = true; clearTimeout(timeout); controller.abort();};
  }, [cursor, epoch, index]);
  const start = index * (page?.limit ?? 50);
  return <section className="panel trade-journal" aria-labelledby="journal-heading" aria-busy={loading}>
    <div className="panel-head"><h2 id="journal-heading">Trade journal</h2>
      {page && <span className="section-meta">{page.total} closed {page.total === 1 ? 'trade' : 'trades'}</span>}
    </div>
    {changed && <p className="panel-note">New records are available. Refresh to view the latest history.</p>}
    {error && <p className="panel-note error-text" role="alert">{error} <button type="button" onClick={() => setEpoch(value => value + 1)}>Retry journal</button></p>}
    {loading && <p className="panel-note" role="status">Loading journal…</p>}
    {!loading && !error && page?.items.length === 0 && <div className="record-empty"><strong>No closed trades yet</strong><p>Records appear here after the exit fill is confirmed.</p></div>}
    {page && !error && page.items.length > 0 && <div className="table-scroll"><table aria-labelledby="journal-heading">
      <thead><tr><th scope="col">Contract / closed</th><th scope="col">Entry</th><th scope="col">Exit</th><th scope="col">Net P&L</th><th scope="col">Close reason</th></tr></thead>
      <tbody>{page.items.map(({payload: trade}) => <tr key={trade.id}>
        <td className="journal-contract"><strong>{trade.symbol}</strong><time className="table-sub" dateTime={trade.exit_time}>{date.format(new Date(trade.exit_time))} ET</time></td>
        <td className="journal-number"><span className="mobile-column" aria-hidden="true">Entry</span>{dollars(trade.entry_price)}</td>
        <td className="journal-number"><span className="mobile-column" aria-hidden="true">Exit</span>{dollars(trade.exit_price)}</td>
        <td className="journal-number journal-pnl"><span className="mobile-column" aria-hidden="true">Net P&L</span><strong className={trade.pnl < 0 ? 'negative' : trade.pnl > 0 ? 'positive' : undefined}>{trade.pnl > 0 ? '+' : ''}{dollars(trade.pnl)}</strong></td>
        <td className="journal-reason"><span className="mobile-column" aria-hidden="true">Close reason</span>{trade.reason}{trade.exit_quote && <span className="table-sub">Exit data: {trade.exit_quote.source || 'Source not recorded'} · {trade.exit_quote.quality}</span>}</td>
      </tr>)}</tbody>
    </table></div>}
    <div className="journal-pagination" aria-label="Journal pages">
      <span aria-live="polite">{!loading && !error && page ? page.total ? 'Showing ' + (start + 1) + '–' + (start + page.items.length) + ' of ' + page.total : '0 records' : 'History'}</span>
      <div><button type="button" disabled={loading || index === 0} onClick={() => setIndex(value => value - 1)}>Newer records</button>
        <button type="button" disabled={loading || !!error || !page?.next_cursor} onClick={() => {
          if (!page?.next_cursor) return;
          setCursors(values => [...values.slice(0, index + 1), page.next_cursor]); setIndex(value => value + 1);
        }}>Older records</button>
        <button type="button" disabled={loading} onClick={refresh}>Refresh latest</button></div>
    </div>
  </section>;
}
