import { Component, computed, DestroyRef, inject, OnInit, signal } from '@angular/core';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import { Title } from '@angular/platform-browser';
import { ActivatedRoute, Router, RouterLink } from '@angular/router';
import {
  catchError,
  distinctUntilChanged,
  EMPTY,
  exhaustMap,
  map,
  merge,
  Observable,
  of,
  startWith,
  Subject,
  switchMap,
  tap,
} from 'rxjs';
import { LoadState } from '../../models/load-state';
import { AnnualRatios } from '../../models/screener';
import { AnnualPeriod, Price, Stock } from '../../models/stock';
import {
  FIRST_PERIOD_YEAR,
  FIRST_PRICE_DATE,
  LAST_PERIOD_YEAR,
  LAST_PRICE_DATE,
} from '../../shared/data-window';
import { formatDate } from '../../shared/date-format';
import { DATA_RIGHTS_URL } from '../../shared/links';
import { exchangeName } from '../../shared/exchange-name';
import { StockService } from '../../services/stock.service';
import { pageTitle } from '../../shared/page-title';
import { StateMessage } from '../../shared/state-message/state-message';
import { AnnualFinancials } from './annual-financials';
import { AnnualRatioTable } from './annual-ratio-table';
import { PriceChart } from './price-chart';
import { PRICE_SERIES_DESCRIPTION } from './price-chart-data';

@Component({
  selector: 'app-stock-details',
  imports: [RouterLink, PriceChart, AnnualFinancials, AnnualRatioTable, StateMessage],
  templateUrl: './stock-details.html',
  styleUrl: './stock-details.css',
})
export class StockDetails implements OnInit {
  private readonly route = inject(ActivatedRoute);
  private readonly router = inject(Router);
  private readonly stockService = inject(StockService);
  private readonly destroyRef = inject(DestroyRef);
  private readonly title = inject(Title);
  private readonly stockRetry = new Subject<void>();
  private readonly pricesRetry = new Subject<void>();
  private readonly financialsRetry = new Subject<void>();
  private readonly ratiosRetry = new Subject<void>();

  readonly priceSeriesDescription = PRICE_SERIES_DESCRIPTION;
  readonly dataRightsUrl = DATA_RIGHTS_URL;
  readonly priceRangeText = `${formatDate(FIRST_PRICE_DATE)} to ${formatDate(LAST_PRICE_DATE)}`;
  readonly periodYearsText = `${FIRST_PERIOD_YEAR}–${LAST_PERIOD_YEAR}`;
  readonly ticker = signal('Unknown');
  readonly stock = signal<Stock | null>(null);
  readonly exchangeName = computed(() => exchangeName(this.stock()?.exchange ?? ''));
  readonly prices = signal<Price[]>([]);
  readonly annualFinancials = signal<AnnualPeriod[]>([]);
  readonly annualRatios = signal<AnnualRatios[]>([]);
  readonly stockLoadState = signal<LoadState>({ status: 'idle' });
  readonly pricesLoadState = signal<LoadState>({ status: 'idle' });
  readonly financialsLoadState = signal<LoadState>({ status: 'idle' });
  readonly ratiosLoadState = signal<LoadState>({ status: 'idle' });
  // The catalogue has no such ticker: trying again cannot help, unlike after a failed download.
  readonly stockNotFound = signal(false);

  ngOnInit(): void {
    this.route.paramMap
      .pipe(
        map((params) => params.get('ticker') ?? 'Unknown'),
        distinctUntilChanged(),
        tap((ticker) => {
          this.ticker.set(ticker);
          this.stock.set(null);
          this.prices.set([]);
          this.annualFinancials.set([]);
          this.annualRatios.set([]);
        }),
        switchMap((ticker) =>
          // The company comes first: only a company of the catalogue, under its own ticker,
          // loads its sections (N153). Each load accepts retries without overlapping requests.
          this.stockRetry.pipe(
            startWith(undefined),
            exhaustMap(() => this.loadStock(ticker)),
            switchMap((stock) => this.loadSections(stock.ticker)),
          ),
        ),
        takeUntilDestroyed(this.destroyRef),
      )
      .subscribe();
  }

  retryStock(): void {
    this.stockRetry.next();
  }

  retryPrices(): void {
    this.pricesRetry.next();
  }

  retryFinancials(): void {
    this.financialsRetry.next();
  }

  retryRatios(): void {
    this.ratiosRetry.next();
  }

  /**
   * The company of the address, emitted only when the address already holds its ticker. An
   * address in another form (`aapl`, `BRK.B`) is replaced by the catalogue's own, which
   * starts this page again under that ticker.
   */
  private loadStock(ticker: string): Observable<Stock> {
    this.stockLoadState.set({ status: 'loading' });
    this.stockNotFound.set(false);
    return this.stockService.findStock(ticker).pipe(
      switchMap((stock) => {
        if (stock === null) {
          this.stockNotFound.set(true);
          this.stockLoadState.set({
            status: 'error',
            message:
              `No company with the ticker "${ticker}" is covered. ` +
              'The site covers 200 large US companies chosen from the S&P 500 at the end of 2024.',
          });
          return EMPTY;
        }
        if (stock.ticker !== ticker) {
          void this.router.navigate(['/stocks', stock.ticker], { replaceUrl: true });
          return EMPTY;
        }
        this.stock.set(stock);
        this.stockLoadState.set({ status: 'ready' });
        // The route gave the tab the ticker; the name is what the page heading shows.
        this.title.setTitle(pageTitle(`${stock.name} (${stock.ticker})`));
        return of(stock);
      }),
      catchError(() => {
        this.stockLoadState.set({ status: 'error', message: 'Failed to load stock details.' });
        return EMPTY;
      }),
    );
  }

  private loadSections(ticker: string): Observable<unknown> {
    return merge(
      this.pricesRetry.pipe(
        startWith(undefined),
        exhaustMap(() => this.loadPrices(ticker)),
      ),
      this.financialsRetry.pipe(
        startWith(undefined),
        exhaustMap(() => this.loadFinancials(ticker)),
      ),
      this.ratiosRetry.pipe(
        startWith(undefined),
        exhaustMap(() => this.loadRatios(ticker)),
      ),
    );
  }

  private loadPrices(ticker: string): Observable<Price[]> {
    this.pricesLoadState.set({ status: 'loading' });
    return this.stockService.getPrices(ticker).pipe(
      tap((prices) => {
        this.prices.set(prices);
        this.pricesLoadState.set({ status: 'ready' });
      }),
      catchError(() => {
        this.pricesLoadState.set({
          status: 'error',
          message: 'Failed to load price history.',
        });
        return EMPTY;
      }),
    );
  }

  private loadFinancials(ticker: string): Observable<AnnualPeriod[]> {
    this.financialsLoadState.set({ status: 'loading' });
    return this.stockService.getAnnualFinancials(ticker).pipe(
      tap((financials) => {
        this.annualFinancials.set(financials);
        this.financialsLoadState.set({ status: 'ready' });
      }),
      catchError(() => {
        this.financialsLoadState.set({
          status: 'error',
          message: 'Failed to load annual financials.',
        });
        return EMPTY;
      }),
    );
  }

  private loadRatios(ticker: string): Observable<AnnualRatios[]> {
    this.ratiosLoadState.set({ status: 'loading' });
    return this.stockService.getAnnualRatios(ticker).pipe(
      tap((ratios) => {
        this.annualRatios.set(ratios);
        this.ratiosLoadState.set({ status: 'ready' });
      }),
      catchError(() => {
        this.ratiosLoadState.set({
          status: 'error',
          message: 'Failed to load annual ratios.',
        });
        return EMPTY;
      }),
    );
  }
}
