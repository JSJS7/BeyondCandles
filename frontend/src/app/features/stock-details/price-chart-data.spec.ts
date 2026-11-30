import { Price } from '../../models/stock';
import {
  formatAxisPrice,
  formatPeriodChange,
  formatPrice,
  periodChange,
  pricesForPreset,
  pricesInRange,
  subtractMonths,
  yearlyTickIndexes,
} from './price-chart-data';

function price(date: string, adjusted = '100'): Price {
  return { date, adjusted_close: adjusted };
}

describe('Price chart ranges and presentation', () => {
  it.each([
    ['2024-03-31', 1, '2024-02-29'],
    ['2023-03-31', 1, '2023-02-28'],
    ['2024-02-29', 12, '2023-02-28'],
    ['2024-01-31', 6, '2023-07-31'],
  ])('clamps %s minus %i months to the valid calendar date %s', (end, months, expected) => {
    expect(subtractMonths(end, months)).toBe(expected);
  });

  it('labels a long axis at equal steps of years, ending with the last year', () => {
    // N32: automatic skipping gave 2015, 2016, 2017, 2019, 2020, 2021, 2023, 2024.
    const years = Array.from({ length: 11 }, (_, index) => 2015 + index);
    const prices = years.flatMap((year) => [price(`${year}-01-05`), price(`${year}-06-05`)]);
    const yearsAt = (indexes: number[] | null) =>
      indexes?.map((index) => Number(prices[index].date.slice(0, 4)));

    expect(yearsAt(yearlyTickIndexes(prices, 8))).toEqual([2015, 2017, 2019, 2021, 2023, 2025]);
    expect(yearsAt(yearlyTickIndexes(prices, 4))).toEqual([2016, 2019, 2022, 2025]);
    expect(yearsAt(yearlyTickIndexes(prices, 11))).toEqual(years);
  });

  it('leaves a series within one calendar year to automatic ticks', () => {
    const oneYear = [price('2025-01-05'), price('2025-06-05')];

    expect(yearlyTickIndexes(oneYear, 8)).toBeNull();
    expect(yearlyTickIndexes([], 8)).toBeNull();
  });

  it('anchors every preset to the last source date rather than today', () => {
    const dates = [
      '2015-01-02',
      '2019-12-19',
      '2019-12-20',
      '2023-12-20',
      '2024-06-20',
      '2024-11-20',
      '2024-12-20',
    ];
    const prices = dates.map((date) => price(date));
    expect(pricesForPreset(prices, '1M').map((row) => row.date)).toEqual(dates.slice(5));
    expect(pricesForPreset(prices, '6M').map((row) => row.date)).toEqual(dates.slice(4));
    expect(pricesForPreset(prices, '1Y').map((row) => row.date)).toEqual(dates.slice(3));
    expect(pricesForPreset(prices, '5Y').map((row) => row.date)).toEqual(dates.slice(2));
    expect(pricesForPreset(prices, 'All')).toEqual(prices);
    expect(prices.map((row) => row.date)).toEqual(dates);
  });

  it('uses available sessions when a calendar cutoff lands on a weekend', () => {
    const prices = ['2024-06-21', '2024-06-24', '2024-07-22'].map((date) => price(date));
    expect(pricesForPreset(prices, '1M').map((row) => row.date)).toEqual([
      '2024-06-24',
      '2024-07-22',
    ]);
    expect(pricesInRange(prices, { start: '2024-06-24', end: '2024-06-24' })).toEqual([prices[1]]);
    expect(pricesForPreset([], '1M')).toEqual([]);
  });

  it.each([
    ['100', '110', '+10.00%'],
    ['100', '90', '-10.00%'],
    ['100', '100', '0.00%'],
  ])('calculates the adjusted-price change from %s to %s as %s', (first, last, expected) => {
    const prices = [price('2024-01-02', first), price('2024-01-03', last)];
    expect(formatPeriodChange(periodChange(prices))).toBe(expected);
  });

  it('reports unavailable changes for missing data or an invalid starting price', () => {
    expect(periodChange([])).toBeNull();
    expect(periodChange([price('2024-01-02')])).toBeNull();
    expect(periodChange([price('2024-01-02', '0'), price('2024-01-03')])).toBeNull();
    expect(periodChange([price('2024-01-02', 'NaN'), price('2024-01-03')])).toBeNull();
    expect(formatPeriodChange(null)).toBe('Not available');
  });

  it('formats USD and avoids a negative rounded zero', () => {
    expect(formatPrice(1234.5)).toBe('$1,234.50');
    expect(formatPeriodChange(-0.0001)).toBe('0.00%');
  });

  it('labels the price axis in whole dollars only when every level is whole', () => {
    // Whole levels need no cents; levels between whole dollars keep them, otherwise $150.00
    // and $150.50 would both read "$150", and a share near $0.50 would show "$0" twice.
    const wideAxis = [0, 50, 100, 1500];
    expect(wideAxis.map((value) => formatAxisPrice(value, wideAxis))).toEqual([
      '$0',
      '$50',
      '$100',
      '$1,500',
    ]);

    const narrowAxis = [150, 150.5, 151];
    expect(narrowAxis.map((value) => formatAxisPrice(value, narrowAxis))).toEqual([
      '$150.00',
      '$150.50',
      '$151.00',
    ]);

    const cheapShare = [0.44, 0.46, 0.48];
    expect(formatAxisPrice(0.46, cheapShare)).toBe('$0.46');
    // A floating-point step still counts as whole.
    expect(formatAxisPrice(300, [0.1 + 0.2 - 0.3, 300])).toBe('$300');
  });
});
