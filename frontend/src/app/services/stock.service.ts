import { Injectable, inject } from '@angular/core';
import { map, Observable, shareReplay } from 'rxjs';
import { AnnualRatios } from '../models/screener';
import { AnnualPeriod, Price, Stock } from '../models/stock';
import { DataService } from './data.service';

/** The ticker as the catalogue writes it: capitals, and a class after a hyphen (BRK.B → BRK-B). */
export function canonicalTicker(text: string): string {
  return text.trim().toUpperCase().replaceAll('.', '-');
}

@Injectable({ providedIn: 'root' })
export class StockService {
  private readonly data = inject(DataService);

  // The search bar and every company page need the list, so it is loaded once per session.
  // A download keeps going when its page closes (refCount: false), so the next page uses it
  // instead of starting again; after a failure the next caller asks again (resets on error).
  private readonly stocks = this.data
    .get<Stock[]>('stocks.json')
    .pipe(shareReplay({ bufferSize: 1, refCount: false }));

  getStocks(): Observable<Stock[]> {
    return this.stocks;
  }

  /**
   * The company of a ticker typed in any case, or null when the catalogue has none. The site
   * has no server, so a missing company file would come back as the app's own page; the list
   * decides first, and only a company on it loads its files (N153).
   */
  findStock(ticker: string): Observable<Stock | null> {
    const wanted = canonicalTicker(ticker);
    return this.stocks.pipe(
      map((stocks) => stocks.find((stock) => stock.ticker === wanted) ?? null),
    );
  }

  getPrices(ticker: string): Observable<Price[]> {
    return this.data.get<Price[]>(`stocks/${encodeURIComponent(ticker)}/prices.json`);
  }

  getAnnualFinancials(ticker: string): Observable<AnnualPeriod[]> {
    return this.data.get<AnnualPeriod[]>(`stocks/${encodeURIComponent(ticker)}/financials.json`);
  }

  getAnnualRatios(ticker: string): Observable<AnnualRatios[]> {
    return this.data.get<AnnualRatios[]>(`stocks/${encodeURIComponent(ticker)}/ratios.json`);
  }
}
