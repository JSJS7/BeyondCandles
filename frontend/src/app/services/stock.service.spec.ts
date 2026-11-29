import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { TestBed } from '@angular/core/testing';
import { Stock } from '../models/stock';
import { canonicalTicker, StockService } from './stock.service';

const STOCKS: Stock[] = [
  { ticker: 'AAPL', name: 'Apple Inc.', exchange: 'NASDAQ', sector: 'Technology' },
  { ticker: 'BRK-B', name: 'Berkshire Hathaway', exchange: 'NYSE', sector: 'Financials' },
];

describe('Stock files', () => {
  let stocks: StockService;
  let http: HttpTestingController;

  beforeEach(() => {
    TestBed.configureTestingModule({
      providers: [provideHttpClient(), provideHttpClientTesting()],
    });
    stocks = TestBed.inject(StockService);
    http = TestBed.inject(HttpTestingController);
  });

  afterEach(() => {
    http.verify();
  });

  it('writes a typed ticker as the catalogue does', () => {
    expect(canonicalTicker(' aapl ')).toBe('AAPL');
    expect(canonicalTicker('brk.b')).toBe('BRK-B');
  });

  it('finds a company typed in another case or with a dot, from one list download', () => {
    const found: (Stock | null)[] = [];
    stocks.findStock('brk.b').subscribe((stock) => found.push(stock));
    http.expectOne('/data/stocks.json').flush(STOCKS);

    stocks.findStock('aapl').subscribe((stock) => found.push(stock));

    http.expectNone('/data/stocks.json');
    expect(found.map((stock) => stock?.ticker)).toEqual(['BRK-B', 'AAPL']);
  });

  it('answers null for a ticker the catalogue lacks, without asking for its files', () => {
    let found: Stock | null | undefined;
    stocks.findStock('ZZZZ').subscribe((stock) => (found = stock));

    http.expectOne('/data/stocks.json').flush(STOCKS);

    expect(found).toBeNull();
  });

  it('asks for the list again after a failed download, so Try again can work', () => {
    stocks.getStocks().subscribe({ error: () => undefined });
    http.expectOne('/data/stocks.json').flush('down', { status: 503, statusText: 'Unavailable' });

    stocks.getStocks().subscribe();

    http.expectOne('/data/stocks.json').flush(STOCKS);
  });

  it('reads the three files of a company under its ticker', () => {
    stocks.getPrices('BRK-B').subscribe();
    stocks.getAnnualFinancials('BRK-B').subscribe();
    stocks.getAnnualRatios('BRK-B').subscribe();

    http.expectOne('/data/stocks/BRK-B/prices.json').flush([]);
    http.expectOne('/data/stocks/BRK-B/financials.json').flush([]);
    http.expectOne('/data/stocks/BRK-B/ratios.json').flush([]);
  });
});
