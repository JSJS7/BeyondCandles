import { Injectable, inject } from '@angular/core';
import { HttpClient } from '@angular/common/http';
import { Observable, timeout } from 'rxjs';

// The site reads files written by `export-static` (DEC-48); `public/data` is served at /data.
// The path starts at the site's root, because a relative one would break on deep addresses
// such as /stocks/AAPL.
const DATA_ROOT = '/data/';

// One limit for every file (N156): it covers the whole download, and a static file has no
// server that could stall, so only a very slow connection reaches it.
const DOWNLOAD_TIMEOUT_MS = 20000;

@Injectable({
  providedIn: 'root',
})
export class DataService {
  private readonly http = inject(HttpClient);

  /** One file of the exported data, such as `stocks.json` or `screener/2020-01-02.json`. */
  get<T>(path: string): Observable<T> {
    return this.http.get<T>(`${DATA_ROOT}${path}`).pipe(timeout(DOWNLOAD_TIMEOUT_MS));
  }
}
