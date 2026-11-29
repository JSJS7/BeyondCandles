import { Injectable, inject } from '@angular/core';
import { Observable, shareReplay } from 'rxjs';
import { ScreenerResponse } from '../models/screener';
import { DataService } from './data.service';

/** Enough for going back and forth between a few dates; each file is about 130 kB. */
const REMEMBERED_DATES = 10;

/**
 * The last session on or before a day, or null before the first one. A weekend or a holiday
 * shows the session before it: no report counts from a day without trading, so the rows are
 * the same (DEC-53).
 */
export function sessionOnOrBefore(sessions: string[], day: string): string | null {
  let found: string | null = null;
  for (const session of sessions) {
    if (session > day) {
      break;
    }
    found = session;
  }
  return found;
}

@Injectable({ providedIn: 'root' })
export class ScreenerService {
  private readonly data = inject(DataService);

  // The sessions that have a screener file, in order; loaded once per session of the site. A
  // download keeps going when the day changes meanwhile (refCount: false); after a failure the
  // next caller asks again (resets on error).
  private readonly sessions = this.data
    .get<string[]>('screener/dates.json')
    .pipe(shareReplay({ bufferSize: 1, refCount: false }));

  /**
   * Files already loaded in this session, oldest first. The data only change with a new
   * export, so going back to the screener shows the table at once instead of asking again.
   */
  private readonly responses = new Map<string, Observable<ScreenerResponse>>();

  getSessions(): Observable<string[]> {
    return this.sessions;
  }

  /** The screener of one session, which must be a day of `getSessions()`. */
  getScreener(session: string): Observable<ScreenerResponse> {
    const remembered = this.responses.get(session);
    if (remembered) {
      return remembered;
    }

    // A request nobody waits for any more is cancelled (refCount), and after a failure the next
    // subscriber asks again; only a completed answer is replayed.
    const request = this.data
      .get<ScreenerResponse>(`screener/${encodeURIComponent(session)}.json`)
      .pipe(shareReplay({ bufferSize: 1, refCount: true }));
    this.responses.set(session, request);

    if (this.responses.size > REMEMBERED_DATES) {
      const oldestDate = this.responses.keys().next().value;
      if (oldestDate !== undefined) {
        this.responses.delete(oldestDate);
      }
    }
    return request;
  }
}
