import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { ComponentFixture, TestBed } from '@angular/core/testing';
import { Title } from '@angular/platform-browser';
import { ActivatedRoute, convertToParamMap, provideRouter, Router } from '@angular/router';
import { BehaviorSubject } from 'rxjs';
import { Stock } from '../../models/stock';
import { period } from '../screener/screener-test-data';
import { StockDetails } from './stock-details';

const LIST = '/data/stocks.json';
const CATALOGUE: Stock[] = [
  { ticker: 'AAPL', name: 'Apple Inc.', exchange: 'NMS', sector: 'Technology' },
  { ticker: 'BRK-B', name: 'Berkshire Hathaway Inc.', exchange: 'NYSE', sector: 'Financials' },
  { ticker: 'MSFT', name: 'Microsoft Corporation', exchange: 'NASDAQ', sector: 'Technology' },
];
const UNAVAILABLE = { status: 503, statusText: 'Service Unavailable' };

function pricesFile(ticker: string): string {
  return `/data/stocks/${ticker}/prices.json`;
}

function financialsFile(ticker: string): string {
  return `/data/stocks/${ticker}/financials.json`;
}

function ratiosFile(ticker: string): string {
  return `/data/stocks/${ticker}/ratios.json`;
}

describe('Stock details', () => {
  let fixture: ComponentFixture<StockDetails>;
  let http: HttpTestingController;
  let routeParams: BehaviorSubject<ReturnType<typeof convertToParamMap>>;

  beforeEach(async () => {
    routeParams = new BehaviorSubject(convertToParamMap({ ticker: 'AAPL' }));

    await TestBed.configureTestingModule({
      imports: [StockDetails],
      providers: [
        provideRouter([]),
        provideHttpClient(),
        provideHttpClientTesting(),
        { provide: ActivatedRoute, useValue: { paramMap: routeParams.asObservable() } },
      ],
    }).compileComponents();

    vi.spyOn(console, 'error').mockImplementation(() => {});
    http = TestBed.inject(HttpTestingController);
    fixture = TestBed.createComponent(StockDetails);
    fixture.detectChanges();
  });

  afterEach(() => {
    // Most tests look at one section; complete the other section files as empty.
    const sectionRequests = http.match(
      (request) =>
        request.url.endsWith('/prices.json') ||
        request.url.endsWith('/financials.json') ||
        request.url.endsWith('/ratios.json'),
    );
    for (const request of sectionRequests) {
      if (!request.cancelled) {
        request.flush([]);
      }
    }
    http.verify();
    vi.restoreAllMocks();
  });

  function loadCatalogue(stocks: Stock[] = CATALOGUE): void {
    http.expectOne(LIST).flush(stocks);
    fixture.detectChanges();
  }

  function openTicker(ticker: string): void {
    routeParams.next(convertToParamMap({ ticker }));
    fixture.detectChanges();
  }

  it('shows a failed list download without claiming that the company does not exist', () => {
    http.expectOne(LIST).flush({}, UNAVAILABLE);
    fixture.detectChanges();

    const text = fixture.nativeElement.textContent;
    expect(text).toContain('Unable to load stock');
    expect(text).toContain('Failed to load stock details.');
    expect(text).not.toContain('Company not found');
    expect(fixture.nativeElement.querySelector('.retry-button')).not.toBeNull();
  });

  it('offers the screener instead of Try again for a ticker the catalogue lacks', () => {
    // N153: the list decides, and no section file is asked for. On the static site a missing
    // file would come back as the app's own page with status 200 and break the sections.
    openTicker('ZZZZ');
    loadCatalogue();

    const page: HTMLElement = fixture.nativeElement;
    expect(page.textContent).toContain('Company not found');
    expect(page.textContent).toContain('No company with the ticker "ZZZZ" is covered.');
    expect(page.querySelector('.retry-button')).toBeNull();
    expect(page.querySelector('a.home-link')?.getAttribute('href')).toBe('/screener');
    http.expectNone(pricesFile('ZZZZ'));
    http.expectNone(financialsFile('ZZZZ'));
    http.expectNone(ratiosFile('ZZZZ'));
  });

  it('loads another company after a missing ticker, from the same list download', () => {
    openTicker('ZZZZ');
    loadCatalogue();
    expect(fixture.nativeElement.textContent).toContain('Company not found');

    openTicker('MSFT');

    http.expectNone(LIST);
    expect(fixture.nativeElement.querySelector('h1').textContent).toBe('Microsoft Corporation');
    expect(fixture.nativeElement.textContent).not.toContain('Company not found');
    http.expectOne(pricesFile('MSFT'));
  });

  it('replaces an address in another case or with a dot by the catalogue ticker', () => {
    // /stocks/aapl and /stocks/BRK.B keep working, but only the canonical address loads files.
    const navigate = vi.spyOn(TestBed.inject(Router), 'navigate').mockResolvedValue(true);
    openTicker('brk.b');
    loadCatalogue();

    expect(navigate).toHaveBeenCalledExactlyOnceWith(['/stocks', 'BRK-B'], { replaceUrl: true });
    http.expectNone(pricesFile('brk.b'));
    http.expectNone(pricesFile('BRK-B'));

    openTicker('BRK-B');

    expect(fixture.nativeElement.querySelector('h1').textContent).toBe('Berkshire Hathaway Inc.');
    http.expectOne(pricesFile('BRK-B'));
    http.expectOne(financialsFile('BRK-B'));
    http.expectOne(ratiosFile('BRK-B'));
  });

  it('shows the full company name above ticker, readable exchange and sector', () => {
    loadCatalogue();

    const header = fixture.nativeElement.querySelector('.company-header');
    // Visual spacing comes from the CSS gap between elements.
    const metadata = header.querySelector('.company-meta').textContent.replace(/\s/g, '');
    expect(header.querySelector('h1').textContent).toBe('Apple Inc.');
    expect(metadata).toBe('AAPL·NASDAQ·Technology');
    expect(header.textContent).not.toContain('USD');
  });

  it('names the browser tab after the company once it has loaded', () => {
    loadCatalogue();

    expect(TestBed.inject(Title).getTitle()).toBe('Apple Inc. (AAPL) · BeyondCandles');
  });

  it('names the source of the prices below the chart, with a link to its terms (M64)', () => {
    loadCatalogue();

    const source: HTMLElement = fixture.nativeElement.querySelector('.price-source');
    expect(source.textContent).toContain("Prices: Yahoo Finance via Benjaminpo's Kaggle dataset.");
    expect(source.querySelector('a')?.getAttribute('href')).toBe(
      'https://github.com/JSJS7/BeyondCandles#data-rights',
    );
  });

  it('cancels the old section files when the selected ticker changes', () => {
    loadCatalogue();
    const oldPrices = http.expectOne(pricesFile('AAPL'));
    const oldFinancials = http.expectOne(financialsFile('AAPL'));

    openTicker('MSFT');

    expect(oldPrices.cancelled).toBe(true);
    expect(oldFinancials.cancelled).toBe(true);
    expect(fixture.nativeElement.querySelector('h1').textContent).toBe('Microsoft Corporation');
  });

  it('stops observing the route and loads no section after destruction', () => {
    // The list download itself may finish: the search bar and the next page use it.
    const pendingList = http.expectOne(LIST);

    fixture.destroy();
    routeParams.next(convertToParamMap({ ticker: 'MSFT' }));
    pendingList.flush(CATALOGUE);

    http.expectNone(LIST);
    http.expectNone(pricesFile('AAPL'));
    http.expectNone(pricesFile('MSFT'));
  });

  it('keeps financials usable when price history fails', () => {
    loadCatalogue();
    http.expectOne(pricesFile('AAPL')).flush({}, UNAVAILABLE);
    http.expectOne(financialsFile('AAPL')).flush([]);
    fixture.detectChanges();

    expect(fixture.nativeElement.textContent).toContain('Failed to load price history.');
    expect(fixture.componentInstance.financialsLoadState().status).toBe('ready');
  });

  it('retries the list after an outage and then loads each section once', () => {
    http.expectOne(LIST).flush({}, UNAVAILABLE);
    fixture.detectChanges();

    fixture.nativeElement.querySelector('.retry-button').click();
    loadCatalogue();

    expect(fixture.nativeElement.querySelector('h1').textContent).toBe('Apple Inc.');
    http.expectOne(pricesFile('AAPL'));
    http.expectOne(financialsFile('AAPL'));
    http.expectOne(ratiosFile('AAPL'));
  });

  it('retries only failed price history and ignores repeated clicks while loading', () => {
    loadCatalogue();
    http.expectOne(pricesFile('AAPL')).flush({}, UNAVAILABLE);
    http.expectOne(financialsFile('AAPL')).flush([]);
    fixture.detectChanges();

    const retry = () =>
      fixture.nativeElement
        .querySelector('[aria-labelledby="price-heading"] .retry-button')
        .click();
    retry();
    retry();
    const request = http.expectOne(pricesFile('AAPL'));
    expect(fixture.componentInstance.pricesLoadState().status).toBe('loading');
    http.expectNone(LIST);
    http.expectNone(financialsFile('AAPL'));

    request.flush([]);
    fixture.detectChanges();
    expect(fixture.componentInstance.pricesLoadState().status).toBe('ready');
  });

  it('keeps retrying financials after repeated failures without reloading prices', () => {
    loadCatalogue();
    http.expectOne(pricesFile('AAPL')).flush([]);
    http.expectOne(financialsFile('AAPL')).flush({}, UNAVAILABLE);
    fixture.detectChanges();

    const retry = () =>
      fixture.nativeElement
        .querySelector('[aria-labelledby="financial-heading"] .retry-button')
        .click();
    retry();
    http.expectOne(financialsFile('AAPL')).flush({}, UNAVAILABLE);
    fixture.detectChanges();
    retry();
    http.expectOne(financialsFile('AAPL')).flush([]);
    fixture.detectChanges();

    expect(fixture.componentInstance.financialsLoadState().status).toBe('ready');
    http.expectNone(pricesFile('AAPL'));
  });

  it('cancels a retry when the selected company changes and loads the new ticker', () => {
    loadCatalogue();
    http.expectOne(pricesFile('AAPL')).flush({}, UNAVAILABLE);
    fixture.detectChanges();
    fixture.nativeElement.querySelector('[aria-labelledby="price-heading"] .retry-button').click();
    const oldRetry = http.expectOne(pricesFile('AAPL'));

    openTicker('MSFT');

    expect(oldRetry.cancelled).toBe(true);
    http.expectOne(pricesFile('MSFT'));
  });

  it('keeps price history usable when financials fail', () => {
    loadCatalogue();
    http.expectOne(pricesFile('AAPL')).flush([]);
    http.expectOne(financialsFile('AAPL')).flush({}, UNAVAILABLE);
    fixture.detectChanges();

    expect(fixture.nativeElement.textContent).toContain('Failed to load annual financials.');
    expect(fixture.componentInstance.pricesLoadState().status).toBe('ready');
  });

  it('shows loaded annual financials in the financial table', () => {
    // Values travel from the file into the table component unchanged.
    loadCatalogue([
      {
        ticker: 'AAPL',
        name: 'Apple',
        exchange: 'NASDAQ',
        sector: 'Technology',
        financial_history_note: 'Earlier periods follow a verified accounting predecessor.',
      },
    ]);
    http.expectOne(pricesFile('AAPL')).flush([]);
    const missing = { status: 'not_available', value: null, variants: [] };
    http.expectOne(financialsFile('AAPL')).flush([
      {
        fiscal_year: 2024,
        period_start: '2023-10-01',
        period_end: '2024-09-28',
        metrics: {
          revenue: { status: 'ready', value: '391035000000', variants: [] },
          net_income: missing,
          eps_diluted: missing,
          equity: missing,
          operating_cash_flow: missing,
        },
      },
    ]);
    fixture.detectChanges();

    const table: HTMLElement = fixture.nativeElement.querySelector('app-annual-financials table');
    expect(table.textContent).toContain('FY 2024');
    expect(table.textContent).toContain('391,035');
    expect(fixture.nativeElement.textContent).toContain(
      'Earlier periods follow a verified accounting predecessor.',
    );
  });

  it('keeps the other sections usable when ratios fail and retries only the ratios', () => {
    loadCatalogue();
    http.expectOne(pricesFile('AAPL')).flush([]);
    http.expectOne(financialsFile('AAPL')).flush([]);
    http.expectOne(ratiosFile('AAPL')).flush({}, UNAVAILABLE);
    fixture.detectChanges();

    expect(fixture.nativeElement.textContent).toContain('Failed to load annual ratios.');
    expect(fixture.componentInstance.financialsLoadState().status).toBe('ready');

    fixture.nativeElement.querySelector('[aria-labelledby="ratios-heading"] .retry-button').click();
    http.expectOne(ratiosFile('AAPL')).flush([]);
    http.expectNone(financialsFile('AAPL'));
    fixture.detectChanges();

    expect(fixture.nativeElement.textContent).toContain('No annual ratios are available');
  });

  it('shows loaded ratios in the ratio table', () => {
    // Values travel from the file into the table component unchanged.
    loadCatalogue();
    http.expectOne(pricesFile('AAPL')).flush([]);
    http.expectOne(financialsFile('AAPL')).flush([]);
    http.expectOne(ratiosFile('AAPL')).flush([
      {
        ...period({ period_start: '2023-10-01', period_end: '2024-09-28' }, { pe: '37.46' }),
        fiscal_year: 2024,
      },
    ]);
    fixture.detectChanges();

    const table = fixture.nativeElement.querySelector('app-annual-ratio-table');
    expect(table.textContent).toContain('FY 2024');
    expect(table.textContent).toContain('37.46');
  });
});
