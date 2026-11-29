import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { TestBed } from '@angular/core/testing';
import { TimeoutError } from 'rxjs';
import { DataService } from './data.service';

describe('Data file download', () => {
  let data: DataService;
  let http: HttpTestingController;

  beforeEach(() => {
    vi.useFakeTimers();
    TestBed.configureTestingModule({
      providers: [provideHttpClient(), provideHttpClientTesting()],
    });
    data = TestBed.inject(DataService);
    http = TestBed.inject(HttpTestingController);
  });

  afterEach(() => {
    http.verify();
    vi.useRealTimers();
  });

  it('reads the file from the root of the site, so deep addresses find it too', () => {
    const onSuccess = vi.fn();
    data.get('stocks.json').subscribe(onSuccess);

    http.expectOne('/data/stocks.json').flush([]);

    expect(onSuccess).toHaveBeenCalledExactlyOnceWith([]);
  });

  it('cancels a download that takes over twenty seconds and reports a timeout', () => {
    const onError = vi.fn();
    data.get('stocks.json').subscribe({ error: onError });
    const request = http.expectOne('/data/stocks.json');

    vi.advanceTimersByTime(19999);
    expect(onError).not.toHaveBeenCalled();
    expect(request.cancelled).toBe(false);

    vi.advanceTimersByTime(1);
    expect(onError).toHaveBeenCalledExactlyOnceWith(expect.any(TimeoutError));
    expect(request.cancelled).toBe(true);
  });

  it('delivers a timely file without reporting a later timeout', () => {
    const onSuccess = vi.fn();
    const onError = vi.fn();
    data.get('stocks.json').subscribe({ next: onSuccess, error: onError });
    http.expectOne('/data/stocks.json').flush([]);

    vi.advanceTimersByTime(20000);
    expect(onSuccess).toHaveBeenCalledExactlyOnceWith([]);
    expect(onError).not.toHaveBeenCalled();
  });
});
