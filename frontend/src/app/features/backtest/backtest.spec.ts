import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { TestBed } from '@angular/core/testing';
import { provideRouter, Router } from '@angular/router';
import { RouterTestingHarness } from '@angular/router/testing';
import { RatioKey } from '../../models/screener';
import { Backtest } from './backtest';
import { backtestResponse, ratioBacktest } from './backtest-test-data';

const SUMMARY_FILE = '/data/backtest.json';
const RATIO_FILE = '/data/backtest/';
const SUMMARY = backtestResponse([ratioBacktest('pe'), ratioBacktest('roa')]);

function detail(ratio: RatioKey) {
  return backtestResponse([ratioBacktest(ratio, true)]);
}

describe('Backtest page', () => {
  let http: HttpTestingController;
  let harness: RouterTestingHarness;

  beforeEach(async () => {
    await TestBed.configureTestingModule({
      providers: [
        provideRouter([
          { path: 'backtest', component: Backtest },
          { path: 'screener', component: Backtest },
        ]),
        provideHttpClient(),
        provideHttpClientTesting(),
      ],
    }).compileComponents();
    http = TestBed.inject(HttpTestingController);
  });

  afterEach(() => http.verify());

  async function open(url: string, ratio: RatioKey): Promise<HTMLElement> {
    harness = await RouterTestingHarness.create(url);
    http.expectOne(SUMMARY_FILE).flush(SUMMARY);
    http.expectOne(`${RATIO_FILE}${ratio}.json`).flush(detail(ratio));
    harness.detectChanges();
    return harness.routeNativeElement as HTMLElement;
  }

  it('opens on P/E and lists every ratio of the answer in the screener order', async () => {
    const page = await open('/backtest', 'pe');

    const rows = [...page.querySelectorAll('.summary-table tbody .ratio-link')];
    expect(rows.map((row) => row.textContent?.trim())).toEqual(['P/E', 'ROA']);
    expect(page.querySelector('#ratio-title')?.textContent).toContain('P/E');
    expect(page.querySelector('.selected-row .ratio-link')?.textContent).toContain('P/E');
  });

  it('shows the ratio from the address also in the list of ratios', async () => {
    // Regression test (review 18.11.2026, B1): the list showed P/E while the tables showed ROA,
    // because its value was set before the options existed.
    const page = await open('/backtest?ratio=roa', 'roa');

    const select = page.querySelector<HTMLSelectElement>('#backtest-ratio');
    expect(select?.value).toBe('roa');
  });

  it('shows the test of the ranking: the mean 1 - 5 and its t-stat', async () => {
    const page = await open('/backtest', 'pe');

    const cells = [...page.querySelectorAll('.summary-table tbody tr')][0].querySelectorAll('td');
    const texts = [...cells].map((cell) => cell.textContent?.trim());
    expect(texts).toContain('+20.0');
    expect(texts).toContain('1.50');
    expect(page.querySelector('.spread-test')?.textContent).toContain(
      't-stat 1.50, from 24 monthly',
    );
  });

  it('shows the volatility and the worst drop under the yearly returns', async () => {
    const page = await open('/backtest', 'pe');

    const rows = [...page.querySelectorAll('.years-table tbody tr')];
    const riskRows = rows.filter((row) => {
      const label = row.querySelector('.year-label')?.textContent?.trim();
      return label === 'Volatility' || label === 'Worst drop';
    });
    const cellTexts = riskRows.map((row) =>
      [...row.querySelectorAll('td')].map((cell) => cell.textContent?.trim()),
    );

    // Five quintiles, the empty 1 − 5 cell, the benchmark, All 200 and the empty Ranked cell.
    expect(cellTexts[0]).toEqual([
      '23.2%',
      '18.0%',
      '18.0%',
      '18.0%',
      '18.0%',
      '',
      '18.1%',
      '18.2%',
      '',
    ]);
    // An empty worst drop shows a dash, not 0%.
    expect(cellTexts[1]).toEqual([
      '-45.3%',
      '-45.3%',
      '-45.3%',
      '-45.3%',
      '—',
      '',
      '-36.0%',
      '-36.3%',
      '',
    ]);
  });

  it('keeps the chosen year in the address, also when another ratio is chosen', async () => {
    // The year is in the address, so that Back from a company page shows the same year again.
    const page = await open('/backtest', 'pe');
    const yearSelect = page.querySelector<HTMLSelectElement>('#holding-year');
    if (yearSelect) {
      yearSelect.value = '2018';
      yearSelect.dispatchEvent(new Event('change'));
    }
    await harness.fixture.whenStable();
    expect(TestBed.inject(Router).url).toBe('/backtest?year=2018');

    const ratioSelect = page.querySelector<HTMLSelectElement>('#backtest-ratio');
    if (ratioSelect) {
      ratioSelect.value = 'roa';
      ratioSelect.dispatchEvent(new Event('change'));
    }
    await harness.fixture.whenStable();
    http.expectOne(`${RATIO_FILE}roa.json`).flush(detail('roa'));
    harness.detectChanges();

    expect(TestBed.inject(Router).url).toBe('/backtest?year=2018&ratio=roa');
    expect(page.querySelector<HTMLSelectElement>('#holding-year')?.value).toBe('2018');
    expect(page.querySelector('.coverage-note')?.textContent).toContain('31 Mar 2018');
  });

  it('shows the year and the costs named in the address', async () => {
    // As after Back from a company page: the page is built again from its address alone.
    const page = await open('/backtest?ratio=pe&year=2018&costs=gross', 'pe');

    expect(page.querySelector<HTMLSelectElement>('#holding-year')?.value).toBe('2018');
    expect(page.querySelector('.coverage-note')?.textContent).toContain('31 Mar 2018');
    // Before costs: 0.2 without the 0.01 of costs.
    const firstQuintile = page.querySelector('.years-table tbody tr td.number-column');
    expect(firstQuintile?.textContent?.trim()).toBe('20.0%');
  });

  it('shows the first year for an unknown or malformed year in the address', async () => {
    const page = await open('/backtest?year=18', 'pe');

    expect(page.querySelector('.coverage-note')?.textContent).toContain('31 Mar 2017');
  });

  it('reads the ratio from the address and says when financial firms are left out', async () => {
    const page = await open('/backtest?ratio=roa', 'roa');

    expect(page.querySelector('#ratio-title')?.textContent).toContain('ROA');
    expect(page.querySelector('.ratio-facts')?.textContent).toContain(
      'Financial firms are left out',
    );
  });

  it('switches the tables between returns after and before costs', async () => {
    const page = await open('/backtest', 'pe');
    const firstQuintile = () =>
      page.querySelector('.years-table tbody tr td.number-column')?.textContent?.trim();
    // After costs by default: 0.2 - 0.01.
    expect(firstQuintile()).toBe('19.0%');

    const before = [...page.querySelectorAll<HTMLButtonElement>('.costs-button')].find((button) =>
      button.textContent?.includes('Before costs'),
    );
    before?.click();
    await harness.fixture.whenStable();
    harness.detectChanges();

    expect(firstQuintile()).toBe('20.0%');
    expect(before?.getAttribute('aria-pressed')).toBe('true');
    // The address names only the costs that differ from the default.
    expect(TestBed.inject(Router).url).toBe('/backtest?costs=gross');

    const after = [...page.querySelectorAll<HTMLButtonElement>('.costs-button')].find((button) =>
      button.textContent?.includes('After costs'),
    );
    after?.click();
    await harness.fixture.whenStable();
    expect(TestBed.inject(Router).url).toBe('/backtest');
  });

  it('keeps the partial year apart from the full years and their summary', async () => {
    const page = await open('/backtest', 'pe');

    const labels = [...page.querySelectorAll('.years-table')][0].querySelectorAll('tbody th');
    const texts = [...labels].map((label) => label.querySelector('.year-label')?.textContent);
    expect(texts).toEqual(['2017', '2018', 'Per year', 'Volatility', 'Worst drop', 'Apr–Dec 2025']);
  });

  it('lists the companies of each quintile and links the same ranking in the screener', async () => {
    const page = await open('/backtest', 'pe');

    // Row n holds the n-th company of every quintile, three columns each.
    const rows = [...page.querySelectorAll('.members-table tbody tr')];
    const tickersOf = (row: Element) =>
      [...row.querySelectorAll('a')].map((link) => link.textContent);
    expect(rows.map(tickersOf)).toEqual([
      ['A1', 'A2', 'A3', 'A4', 'A5'],
      ['B1', 'B2', 'B3', 'B4', 'B5'],
    ]);
    expect(rows[0].querySelectorAll('td')[1].textContent?.trim()).toBe('12.50');
    const screenerLink = page.querySelector('.coverage-note a');
    expect(screenerLink?.getAttribute('href')).toBe('/screener?date=2017-03-31&sort=pe&dir=asc');
  });

  it('leaves the cells of a shorter quintile empty, so the columns stay in line', async () => {
    // With 171 companies the first quintile holds 35 and the last 34: the table's last row
    // must keep the last quintile's three columns, empty.
    harness = await RouterTestingHarness.create('/backtest');
    http.expectOne(SUMMARY_FILE).flush(SUMMARY);
    const answer = detail('pe');
    answer.ratios[0].periods[0].quintiles[4].members?.pop();
    http.expectOne(`${RATIO_FILE}pe.json`).flush(answer);
    harness.detectChanges();
    const page = harness.routeNativeElement as HTMLElement;

    const lastRow = [...page.querySelectorAll('.members-table tbody tr')][1];
    const cells = [...lastRow.querySelectorAll('td')];
    expect(cells.length).toBe(15);
    expect(cells.slice(12).map((cell) => cell.textContent?.trim())).toEqual(['', '', '']);
    expect(cells[9].textContent?.trim()).toBe('B4');
  });

  it('loads the companies of a newly chosen ratio and keeps the summary', async () => {
    await open('/backtest', 'pe');

    await TestBed.inject(Router).navigateByUrl('/backtest?ratio=roa');
    harness.detectChanges();

    http.expectNone(SUMMARY_FILE);
    http.expectOne(`${RATIO_FILE}roa.json`).flush(detail('roa'));
  });

  it('offers Try again after a failed summary and loads it on request', async () => {
    harness = await RouterTestingHarness.create('/backtest');
    http.expectOne(SUMMARY_FILE).flush('down', { status: 503, statusText: 'Unavailable' });
    http.expectOne(`${RATIO_FILE}pe.json`).flush(detail('pe'));
    harness.detectChanges();
    const page = harness.routeNativeElement as HTMLElement;

    const retry = page.querySelector<HTMLButtonElement>('.retry-button');
    expect(retry).not.toBeNull();
    retry?.click();
    http.expectOne(SUMMARY_FILE).flush(SUMMARY);
    harness.detectChanges();

    expect(page.querySelector('.summary-table')).not.toBeNull();
  });

  it('brings the chosen ratio into view after a plain click in the summary only', async () => {
    // Review 19.11.2026: the ratio's tables start below the first screen, so a click in the
    // summary changed only the highlighted row in view. Ctrl + click opens a tab instead.
    const page = await open('/backtest', 'pe');
    const scrolled = vi.fn();
    const originalScroll = Element.prototype.scrollIntoView;
    Element.prototype.scrollIntoView = scrolled;
    onTestFinished(() => {
      Element.prototype.scrollIntoView = originalScroll;
    });
    const roaLink = [...page.querySelectorAll<HTMLAnchorElement>('.ratio-link')].find(
      (link) => link.textContent?.trim() === 'ROA',
    );

    roaLink?.dispatchEvent(
      new MouseEvent('click', { bubbles: true, cancelable: true, ctrlKey: true }),
    );
    expect(scrolled).not.toHaveBeenCalled();

    roaLink?.click();
    await harness.fixture.whenStable();
    http.expectOne(`${RATIO_FILE}roa.json`).flush(detail('roa'));
    harness.detectChanges();

    expect(scrolled).toHaveBeenCalledTimes(1);
    expect(document.activeElement?.id).toBe('backtest-ratio');
    expect(page.querySelector<HTMLSelectElement>('#backtest-ratio')?.value).toBe('roa');
  });

  it('loads the summary and the companies with one Try again when both failed', async () => {
    // Regression test (review 19.11.2026): with the files unreachable both requests fail, but only the
    // summary's error shows; one Try again left the companies' error behind, so a second was
    // needed.
    harness = await RouterTestingHarness.create('/backtest');
    http.expectOne(SUMMARY_FILE).flush('down', { status: 503, statusText: 'Unavailable' });
    http
      .expectOne(`${RATIO_FILE}pe.json`)
      .flush('down', { status: 503, statusText: 'Unavailable' });
    harness.detectChanges();
    const page = harness.routeNativeElement as HTMLElement;

    page.querySelector<HTMLButtonElement>('.retry-button')?.click();
    http.expectOne(SUMMARY_FILE).flush(SUMMARY);
    http.expectOne(`${RATIO_FILE}pe.json`).flush(detail('pe'));
    harness.detectChanges();

    expect(page.querySelector('.retry-button')).toBeNull();
    expect(page.querySelectorAll('.members-table tbody a').length).toBeGreaterThan(0);
  });
});
