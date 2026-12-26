/** Process-local usage-report pricing coverage; not gateway actual billing.
 * Routing snapshots intentionally do not restore this estimate.
 */
export interface CostEstimate {
  scope: "process_local_usage_reports";
  subtotal_usd: number | null;
  usage_rows: number;
  priced_rows: number;
  unpriced_rows: number;
  available: boolean;
  complete: boolean;
}

export class LiveCostEstimate {
  private usageRows = 0;
  private pricedRows = 0;
  private subtotal = 0;

  record(price: number | null): number | null {
    this.usageRows += 1;
    if (price === null || !Number.isFinite(price) || price < 0
      || !Number.isFinite(this.subtotal + price)) return null;
    this.subtotal += price;
    this.pricedRows += 1;
    return price;
  }

  snapshot(): CostEstimate {
    const available = this.pricedRows > 0;
    return {
      scope: "process_local_usage_reports",
      subtotal_usd: available ? this.subtotal : null,
      usage_rows: this.usageRows,
      priced_rows: this.pricedRows,
      unpriced_rows: this.usageRows - this.pricedRows,
      available,
      complete: available && this.pricedRows === this.usageRows,
    };
  }
}
