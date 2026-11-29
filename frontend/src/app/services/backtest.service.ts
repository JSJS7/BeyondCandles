import { Injectable, inject } from '@angular/core';
import { Observable, shareReplay } from 'rxjs';
import { BacktestResponse } from '../models/backtest';
import { RatioKey } from '../models/screener';
import { DataService } from './data.service';

@Injectable({ providedIn: 'root' })
export class BacktestService {
  private readonly data = inject(DataService);

  // Files already loaded in this session. The result only changes with a new export, so going
  // back to the page shows it at once instead of asking again.
  private summary: Observable<BacktestResponse> | null = null;
  private readonly details = new Map<RatioKey, Observable<BacktestResponse>>();

  /** Every ratio by year, without the companies in each quintile. */
  getSummary(): Observable<BacktestResponse> {
    if (this.summary === null) {
      this.summary = this.remembered('backtest.json');
    }
    return this.summary;
  }

  /** One ratio with the companies of every quintile. */
  getRatio(ratio: RatioKey): Observable<BacktestResponse> {
    let request = this.details.get(ratio);
    if (request === undefined) {
      request = this.remembered(`backtest/${encodeURIComponent(ratio)}.json`);
      this.details.set(ratio, request);
    }
    return request;
  }

  // A request nobody waits for any more is cancelled (refCount), and after a failure the next
  // subscriber asks again; only a completed answer is replayed.
  private remembered(path: string): Observable<BacktestResponse> {
    return this.data
      .get<BacktestResponse>(path)
      .pipe(shareReplay({ bufferSize: 1, refCount: true }));
  }
}
