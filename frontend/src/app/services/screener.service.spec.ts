import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { TestBed } from '@angular/core/testing';
import { ScreenerService, sessionOnOrBefore } from './screener.service';

const FILE = '/data/screener/';

describe('Screener files', () => {
  let screener: ScreenerService;
  let http: HttpTestingController;

  beforeEach(() => {
    TestBed.configureTestingModule({
      providers: [provideHttpClient(), provideHttpClientTesting()],
    });
    screener = TestBed.inject(ScreenerService);
    http = TestBed.inject(HttpTestingController);
  });

  afterEach(() => {
    http.verify();
  });

  it('reads the file of a session once and answers a second visit from memory', () => {
    // Coming back from a company page must not wait for the same answer again.
    const answers: unknown[] = [];
    screener.getScreener('2025-12-31').subscribe((answer) => answers.push(answer));
    http.expectOne(`${FILE}2025-12-31.json`).flush({ rows: [] });

    screener.getScreener('2025-12-31').subscribe((answer) => answers.push(answer));

    http.expectNone(`${FILE}2025-12-31.json`);
    expect(answers).toEqual([{ rows: [] }, { rows: [] }]);
  });

  it('asks again after a failed request, so Retry can still work', () => {
    screener.getScreener('2025-12-31').subscribe({ error: () => undefined });
    http
      .expectOne(`${FILE}2025-12-31.json`)
      .flush('down', { status: 503, statusText: 'Unavailable' });

    screener.getScreener('2025-12-31').subscribe();

    http.expectOne(`${FILE}2025-12-31.json`).flush({ rows: [] });
  });

  it('cancels a request left before its answer and asks again on the next visit', () => {
    // Choosing another date leaves the old request; it must not be kept alive as the remembered answer.
    const subscription = screener.getScreener('2025-12-31').subscribe();
    const abandoned = http.expectOne(`${FILE}2025-12-31.json`);
    subscription.unsubscribe();

    screener.getScreener('2025-12-31').subscribe();

    expect(abandoned.cancelled).toBe(true);
    http.expectOne(`${FILE}2025-12-31.json`).flush({ rows: [] });
  });

  it('forgets the oldest date after ten, so memory stays small', () => {
    // Eleven different dates: the first one drops out and is asked for again.
    for (let day = 1; day <= 11; day++) {
      const date = `2025-01-${String(day).padStart(2, '0')}`;
      screener.getScreener(date).subscribe();
      http.expectOne(`${FILE}${date}.json`).flush({ rows: [] });
    }

    screener.getScreener('2025-01-11').subscribe();
    http.expectNone(`${FILE}2025-01-11.json`);
    screener.getScreener('2025-01-01').subscribe();
    http.expectOne(`${FILE}2025-01-01.json`).flush({ rows: [] });
  });

  it('reads the list of sessions once', () => {
    const lists: string[][] = [];
    screener.getSessions().subscribe((sessions) => lists.push(sessions));
    http.expectOne('/data/screener/dates.json').flush(['2016-03-31', '2016-04-01']);

    screener.getSessions().subscribe((sessions) => lists.push(sessions));

    http.expectNone('/data/screener/dates.json');
    expect(lists).toEqual([
      ['2016-03-31', '2016-04-01'],
      ['2016-03-31', '2016-04-01'],
    ]);
  });
});

describe('Session of a chosen day', () => {
  // 29 Mar 2018 was the last session before Good Friday (30 Mar) and the weekend.
  const SESSIONS = ['2018-03-28', '2018-03-29', '2018-04-02'];

  it('keeps a session as it is', () => {
    expect(sessionOnOrBefore(SESSIONS, '2018-03-28')).toBe('2018-03-28');
  });

  it('turns a holiday or a weekend into the session before it', () => {
    expect(sessionOnOrBefore(SESSIONS, '2018-03-30')).toBe('2018-03-29');
    expect(sessionOnOrBefore(SESSIONS, '2018-04-01')).toBe('2018-03-29');
  });

  it('finds none before the first session', () => {
    expect(sessionOnOrBefore(SESSIONS, '2018-03-27')).toBeNull();
  });
});
