/** Coordinates early writes for a single recorder cycle. The shared upstream
 * request reports each index as it resolves. Late and failed early writes fall
 * back to the regular observation path, using the same snapshot identity.
 */
export function createIndependentRecorder<T extends { symbol: string; timestamp: string }>(
  cutoffMs: number,
  write: (market: T) => Promise<boolean>,
  now: () => number = Date.now,
) {
  const writes = new Map<string, Promise<boolean>>();
  return {
    observe(market: T): void {
      if (market.symbol !== 'NIFTY' && market.symbol !== 'SENSEX') return;
      const started = Date.parse(market.timestamp);
      if (!Number.isFinite(started) || started < cutoffMs - 30_000 ||
          started >= cutoffMs || now() >= cutoffMs || writes.has(market.symbol)) return;
      writes.set(market.symbol, Promise.resolve().then(() => {
        if (now() >= cutoffMs) return false;
        return write(market);
      }).catch(() => false));
    },
    async completed(): Promise<Set<string>> {
      const outcomes = await Promise.all([...writes].map(async ([symbol, result]) => ({
        symbol, written: await result,
      })));
      return new Set(outcomes.filter(outcome => outcome.written).map(outcome => outcome.symbol));
    },
  };
}
